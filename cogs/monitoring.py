import discord
from discord import app_commands
from discord.ext import commands, tasks
import config
import os
import json
from utils.api import proxmox_wrapper, get_device_node_and_type, vmid_autocomplete
from utils.common import check_access

MONITOR_LIST_FILE = 'monitor_list.json'

def load_monitor_list() -> list[int]:
    """Loads the list of monitored VMIDs from a JSON file."""
    if not os.path.exists(MONITOR_LIST_FILE):
        # Initialize with config values if file doesn't exist
        initial_list = getattr(config, 'MONITOR_VM_IDS', [])
        save_monitor_list(initial_list)
        return initial_list
    try:
        with open(MONITOR_LIST_FILE, 'r') as f:
            return json.load(f)
    except Exception as e:
        print(f"Error loading monitor list: {e}")
        return []

def save_monitor_list(ids: list[int]):
    """Saves the list of monitored VMIDs to a JSON file."""
    try:
        with open(MONITOR_LIST_FILE, 'w') as f:
            json.dump(ids, f)
    except Exception as e:
        print(f"Error saving monitor list: {e}")

class Monitoring(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.alert_states = {}  # Tracks alert states: {vmid: {'cpu': bool, 'mem': bool}}
        self.monitor_vms.start()

    def cog_unload(self):
        self.monitor_vms.cancel()

    # --- 異常監視タスク ---
    @tasks.loop(minutes=1)
    async def monitor_vms(self):
        """
        A background task that checks the status of monitored VMs every minute.
        監視対象VMのステータスを1分ごとにチェックするバックグラウンドタスクです。

        If a VM listed in the persistent monitoring list is found to be in a 'stopped' state,
        an alert message is sent to the configured alert channel.
        永続化された監視リストに記載されたVMが「停止(stopped)」状態である場合、
        設定された通知チャンネルにアラートメッセージを送信します。

        Also checks for high CPU and Memory usage based on configured thresholds.
        設定された閾値に基づいて、高いCPU使用率およびメモリ使用率もチェックします。
        """
        channel = self.bot.get_channel(config.ALERT_CHANNEL_ID)
        if not channel: return

        monitored_ids = load_monitor_list()
        cpu_threshold = getattr(config, 'CPU_THRESHOLD', 90)
        ram_threshold = getattr(config, 'RAM_THRESHOLD', 90)

        for vmid in monitored_ids:
            try:
                node, vm_type = await get_device_node_and_type(vmid)
                if not node or not vm_type:
                    continue

                # Async wrapper usage
                resource = getattr(proxmox_wrapper.client.nodes(node), vm_type)(vmid)
                status_data = await proxmox_wrapper.run_blocking(resource.status.current.get)
                vm_name = status_data.get("name", "Unknown")

                # Initialize alert state for this VM if not exists
                if vmid not in self.alert_states:
                    self.alert_states[vmid] = {'cpu': False, 'mem': False}

                if status_data.get('status') == 'stopped':
                    # Only alert if not already alerted for stopped (optional logic, but sticking to simple existing behavior + metrics reset)
                    # Note: Original code alerted every loop if stopped. Keeping that behavior for 'stopped' as it's critical.
                    # Reset metrics alerts if stopped
                    self.alert_states[vmid] = {'cpu': False, 'mem': False}
                    await channel.send(f'🚨 **緊急**: VMID {vmid} ({vm_name}) が停止しています！')
                    continue

                # --- Metrics Monitoring ---

                # CPU Usage (Proxmox returns 0.0-1.0 usually, but sometimes weighted. Assuming 0-1 float for % calculation)
                # status_data['cpu'] is typically a float.
                cpu_usage = status_data.get('cpu', 0) * 100

                if cpu_usage > cpu_threshold:
                    if not self.alert_states[vmid]['cpu']:
                        await channel.send(f'⚠️ **Warning**: VMID {vmid} ({vm_name}) CPU使用率が高騰しています: {cpu_usage:.1f}% (閾値: {cpu_threshold}%)')
                        self.alert_states[vmid]['cpu'] = True
                else:
                    if self.alert_states[vmid]['cpu']:
                        await channel.send(f'✅ **Info**: VMID {vmid} ({vm_name}) CPU使用率が正常に戻りました: {cpu_usage:.1f}%')
                        self.alert_states[vmid]['cpu'] = False

                # Memory Usage
                mem_curr = status_data.get('mem', 0)
                mem_max = status_data.get('maxmem', 1)  # Avoid division by zero
                mem_usage = (mem_curr / mem_max) * 100

                if mem_usage > ram_threshold:
                    if not self.alert_states[vmid]['mem']:
                        await channel.send(f'⚠️ **Warning**: VMID {vmid} ({vm_name}) メモリ使用率が高騰しています: {mem_usage:.1f}% (閾値: {ram_threshold}%)')
                        self.alert_states[vmid]['mem'] = True
                else:
                    if self.alert_states[vmid]['mem']:
                         await channel.send(f'✅ **Info**: VMID {vmid} ({vm_name}) メモリ使用率が正常に戻りました: {mem_usage:.1f}%')
                         self.alert_states[vmid]['mem'] = False

            except Exception as e:
                print(f"Monitor Error {vmid}: {e}")

    @monitor_vms.before_loop
    async def before_monitor(self):
        """
        A hook called before the `monitor_vms` loop starts.
        `monitor_vms` ループが開始する前に呼び出されるフックです。

        Waits until the bot is fully ready before starting the monitoring loop.
        監視ループを開始する前に、Botの準備が完了するのを待ちます。
        """
        await self.bot.wait_until_ready()

    # Monitor Group
    monitor_group = app_commands.Group(name="monitor", description="監視対象の管理")

    @monitor_group.command(name="add", description="監視対象に追加")
    @app_commands.describe(vmid="対象のVMID")
    @app_commands.autocomplete(vmid=vmid_autocomplete)
    async def monitor_add(self, interaction: discord.Interaction, vmid: int):
        """
        Adds a VMID to the monitoring list.
        監視リストにVMIDを追加します。
        """
        if error := check_access(interaction):
            await interaction.response.send_message(error, ephemeral=True)
            return

        current_list = load_monitor_list()
        if vmid in current_list:
            await interaction.response.send_message(f"⚠️ VMID {vmid} は既に監視対象です。", ephemeral=True)
            return

        # Check if VM exists
        node, vm_type = await get_device_node_and_type(vmid)
        if not node:
             await interaction.response.send_message(f"❌ VMID {vmid} が見つかりません。", ephemeral=True)
             return

        current_list.append(vmid)
        save_monitor_list(current_list)
        await interaction.response.send_message(f"✅ 監視対象に追加: VMID {vmid}")

    @monitor_group.command(name="remove", description="監視対象から削除")
    @app_commands.describe(vmid="対象のVMID")
    @app_commands.autocomplete(vmid=vmid_autocomplete)
    async def monitor_remove(self, interaction: discord.Interaction, vmid: int):
        """
        Removes a VMID from the monitoring list.
        監視リストからVMIDを削除します。
        """
        if error := check_access(interaction):
            await interaction.response.send_message(error, ephemeral=True)
            return

        current_list = load_monitor_list()
        if vmid not in current_list:
            await interaction.response.send_message(f"⚠️ VMID {vmid} は監視対象ではありません。", ephemeral=True)
            return

        current_list.remove(vmid)
        save_monitor_list(current_list)
        await interaction.response.send_message(f"🗑️ 監視対象から削除: VMID {vmid}")

    @monitor_group.command(name="list", description="監視対象一覧")
    async def monitor_list_cmd(self, interaction: discord.Interaction):
        """
        Lists all monitored VMIDs.
        監視対象のVMID一覧を表示します。
        """
        if error := check_access(interaction):
            await interaction.response.send_message(error, ephemeral=True)
            return

        current_list = load_monitor_list()
        if not current_list:
            await interaction.response.send_message("監視対象はありません。")
            return

        await interaction.response.defer()

        embed = discord.Embed(title="👀 Monitored VMs", color=discord.Color.gold())
        lines = []

        # Try to resolve names
        try:
            resources = await proxmox_wrapper.run_blocking(proxmox_wrapper.client.cluster.resources.get, type='vm')
            resource_map = {int(r['vmid']): r for r in resources}
        except Exception as e:
            print(f"Error fetching resources for monitor list: {e}")
            resource_map = {}

        for vmid in current_list:
            res = resource_map.get(vmid)
            if res:
                 lines.append(f"• **{vmid}**: {res.get('name')} ({res.get('type')}) - {res.get('status')}")
            else:
                 lines.append(f"• **{vmid}**: (Unknown/Deleted)")

        embed.description = "\n".join(lines)
        await interaction.followup.send(embed=embed)

async def setup(bot):
    await bot.add_cog(Monitoring(bot))
