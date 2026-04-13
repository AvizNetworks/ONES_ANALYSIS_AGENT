"""
SSH Monitor Agent
------------------
Connects to the application server via SSH, escalates to root (sudo su),
and collects comprehensive ONES platform health data:
  - Docker container status, stats, restarts, health checks
  - Docker inspect for OOM kills, restart policies, uptime
  - Host memory, swap, disk, CPU
  - Recent error logs from ONES containers

Returns a structured dict with raw text + parsed anomalies.
"""

import logging
import re
import time
from typing import Optional

import paramiko

log = logging.getLogger(__name__)


def collect_server_metrics(config) -> dict:
    """
    SSH into the server, sudo su to root, and collect all health metrics.

    Returns:
        {
          "containers":   list[dict],   # parsed docker ps rows
          "stats":        list[dict],   # parsed docker stats rows
          "memory":       dict,         # host RAM info
          "disk":         list[dict],   # disk partitions
          "logs":         dict,         # {container_name: last_50_lines}
          "raw":          dict,         # raw command outputs
          "anomalies":    list[str],    # pre-flagged issues
          "error":        str | None    # SSH connection error if any
        }
    """
    result = {
        "containers": [],
        "stats": [],
        "memory": {},
        "disk": [],
        "logs": {},
        "raw": {},
        "anomalies": [],
        "error": None,
    }

    client = _connect(config)
    if client is None:
        result["error"] = "SSH connection failed — check SSH_HOST, SSH_USER, SSH_PASSWORD/SSH_KEY_PATH in config.py"
        return result

    try:
        # Open interactive shell and escalate to root
        shell = _open_root_shell(client, config)
        if shell is None:
            result["error"] = "Failed to escalate to root (sudo su failed)"
            client.close()
            return result

        # ── Docker containers ─────────────────────────────────────────────────
        raw_ps = _shell_cmd(shell,
            "docker ps -a --format 'table {{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Image}}\t{{.Ports}}'")
        result["raw"]["docker_ps"] = raw_ps
        result["containers"] = _parse_docker_ps(raw_ps)

        # ── Docker stats ──────────────────────────────────────────────────────
        raw_stats = _shell_cmd(shell,
            "docker stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.NetIO}}\t{{.BlockIO}}\t{{.PIDs}}'")
        result["raw"]["docker_stats"] = raw_stats
        result["stats"] = _parse_docker_stats(raw_stats)

        # ── Docker restart counts & uptime ────────────────────────────────────
        raw_restarts = _shell_cmd(shell,
            "docker ps -a --format '{{.Names}}\t{{.Status}}\t{{.RunningFor}}' "
            "| sort")
        result["raw"]["docker_restarts"] = raw_restarts

        # ── Docker containers with non-zero restart counts ────────────────────
        raw_restart_counts = _shell_cmd(shell,
            "docker inspect --format '{{.Name}}\t{{.RestartCount}}\t{{.State.OOMKilled}}\t{{.State.Status}}\t{{.State.StartedAt}}' "
            "$(docker ps -aq) 2>/dev/null | sed 's|^/||'")
        result["raw"]["docker_inspect"] = raw_restart_counts

        # ── Docker health checks ──────────────────────────────────────────────
        raw_health = _shell_cmd(shell,
            "docker inspect --format '{{.Name}}\t{{.State.Health.Status}}' "
            "$(docker ps -aq) 2>/dev/null | sed 's|^/||' | grep -v '<no value>'")
        result["raw"]["docker_health"] = raw_health

        # ── Docker top CPU/memory consumers ───────────────────────────────────
        raw_top_containers = _shell_cmd(shell,
            "docker stats --no-stream --format '{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}' "
            "| sort -t'\t' -k2 -rn | head -15")
        result["raw"]["docker_top_consumers"] = raw_top_containers

        # ── Host memory (detailed, in MiB for precision) ──────────────────────
        raw_mem = _shell_cmd(shell, "free -m")
        result["raw"]["memory"] = raw_mem
        result["memory"] = _parse_free(raw_mem)

        # ── Swap details ──────────────────────────────────────────────────────
        raw_swap = _shell_cmd(shell, "swapon --show --bytes 2>/dev/null || swapon -s")
        result["raw"]["swap"] = raw_swap

        # ── Disk usage ────────────────────────────────────────────────────────
        raw_disk = _shell_cmd(shell,
            "df -h --output=source,size,used,avail,pcent,target | grep -v tmpfs | grep -v udev")
        result["raw"]["disk"] = raw_disk
        result["disk"] = _parse_df(raw_disk)

        # ── CPU / process snapshot ────────────────────────────────────────────
        raw_top = _shell_cmd(shell, "top -b -n 1 | head -n 30")
        result["raw"]["top"] = raw_top

        # ── System uptime & load ──────────────────────────────────────────────
        raw_uptime = _shell_cmd(shell, "uptime")
        result["raw"]["uptime"] = raw_uptime

        # ── Docker disk usage ─────────────────────────────────────────────────
        raw_docker_disk = _shell_cmd(shell, "docker system df 2>/dev/null")
        result["raw"]["docker_disk"] = raw_docker_disk

        # ── Recent logs for each container (focus on errors) ──────────────────
        for c in result["containers"]:
            name = c.get("name", "")
            if not name:
                continue
            logs = _shell_cmd(shell,
                f"docker logs --tail 100 {name} 2>&1 | grep -i -E 'error|exception|fatal|oom|killed|panic|fail|warn' | tail -30")
            result["logs"][name] = logs

        # ── Flag anomalies ────────────────────────────────────────────────────
        result["anomalies"] = _detect_anomalies(result, config)

    except Exception as e:
        log.error("SSH monitoring error: %s", e)
        result["error"] = str(e)
    finally:
        client.close()

    return result


# ─── SSH connection & root shell ───────────────────────────────────────────────

def _connect(config) -> Optional[paramiko.SSHClient]:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        kwargs = dict(
            hostname=config.SSH_HOST,
            port=config.SSH_PORT,
            username=config.SSH_USER,
            timeout=15,
        )
        if config.SSH_KEY_PATH:
            kwargs["key_filename"] = config.SSH_KEY_PATH
        else:
            kwargs["password"] = config.SSH_PASSWORD
        client.connect(**kwargs)
        log.info("SSH connected to %s", config.SSH_HOST)
        return client
    except Exception as e:
        log.error("SSH connect failed: %s", e)
        return None


def _open_root_shell(client: paramiko.SSHClient, config) -> Optional[paramiko.Channel]:
    """Open an interactive shell and escalate to root via sudo su."""
    try:
        shell = client.invoke_shell(width=250, height=50)
        shell.settimeout(30)
        time.sleep(0.5)
        _read_shell_buffer(shell)  # clear welcome banner

        # Escalate to root
        shell.send("sudo su\n")
        time.sleep(1)
        output = _read_shell_buffer(shell)

        # If prompted for password, send it
        if "password" in output.lower():
            shell.send(config.SSH_PASSWORD + "\n")
            time.sleep(1)
            output = _read_shell_buffer(shell)

        # Verify we are root
        shell.send("whoami\n")
        time.sleep(0.5)
        whoami = _read_shell_buffer(shell)
        if "root" in whoami:
            log.info("Escalated to root successfully")
            return shell
        else:
            log.warning("sudo su may have failed, whoami returned: %s", whoami.strip())
            # Still return the shell — commands may work via docker group
            return shell

    except Exception as e:
        log.error("Failed to open root shell: %s", e)
        return None


def _read_shell_buffer(shell: paramiko.Channel) -> str:
    """Read all available data from the shell buffer."""
    output = ""
    while shell.recv_ready():
        chunk = shell.recv(65536).decode(errors="replace")
        output += chunk
    return output


def _shell_cmd(shell: paramiko.Channel, cmd: str, timeout: int = 30) -> str:
    """Execute a command in the interactive root shell and capture output."""
    # Use a unique marker to know when the command has finished
    marker = f"__CMD_DONE_{id(cmd)}__"
    shell.send(f"{cmd}\n")
    shell.send(f"echo {marker}\n")

    output = ""
    start = time.time()
    while time.time() - start < timeout:
        time.sleep(0.3)
        if shell.recv_ready():
            chunk = shell.recv(65536).decode(errors="replace")
            output += chunk
            if marker in output:
                break

    # Clean up: remove the command echo, the marker line, and shell prompts
    lines = output.splitlines()
    cleaned = []
    for line in lines:
        # Skip the echoed command itself
        if line.strip() == cmd.strip():
            continue
        if line.strip().startswith("echo " + marker.split("_")[0]):
            continue
        # Skip the marker line
        if marker in line:
            continue
        # Skip obvious prompt lines (root@..., $, #)
        stripped = line.strip()
        if stripped.endswith("# " + cmd.split()[0]) if cmd.split() else False:
            continue
        if stripped == "#" or stripped == "$":
            continue
        cleaned.append(line)

    return "\n".join(cleaned).strip()


# ─── Parsers ───────────────────────────────────────────────────────────────────

def _parse_docker_ps(raw: str) -> list[dict]:
    rows = []
    lines = raw.splitlines()
    for line in lines:
        # Skip header and empty lines
        if not line.strip() or line.startswith("CONTAINER") or "NAMES" in line:
            continue
        parts = line.split("\t")
        if len(parts) >= 3:
            rows.append({
                "id":     parts[0].strip(),
                "name":   parts[1].strip() if len(parts) > 1 else "",
                "status": parts[2].strip() if len(parts) > 2 else "",
                "image":  parts[3].strip() if len(parts) > 3 else "",
                "ports":  parts[4].strip() if len(parts) > 4 else "",
            })
    return rows


def _parse_docker_stats(raw: str) -> list[dict]:
    rows = []
    lines = raw.splitlines()
    for line in lines:
        if not line.strip() or line.startswith("NAME") or "CPU" in line.split("\t")[0] if "\t" in line else False:
            continue
        parts = line.split("\t")
        if len(parts) >= 4:
            mem_perc_str = parts[3].strip().replace("%", "")
            try:
                mem_perc = float(mem_perc_str)
            except ValueError:
                mem_perc = 0.0
            cpu_str = parts[1].strip().replace("%", "")
            try:
                cpu_perc = float(cpu_str)
            except ValueError:
                cpu_perc = 0.0
            rows.append({
                "name":      parts[0].strip(),
                "cpu_perc":  parts[1].strip(),
                "cpu_float": cpu_perc,
                "mem_usage": parts[2].strip(),
                "mem_perc":  mem_perc,
                "net_io":    parts[4].strip() if len(parts) > 4 else "",
                "block_io":  parts[5].strip() if len(parts) > 5 else "",
                "pids":      parts[6].strip() if len(parts) > 6 else "",
            })
    return rows


def _parse_free(raw: str) -> dict:
    """Parse `free -m` output (values in MiB)."""
    result = {}
    for line in raw.splitlines():
        lower = line.lower()
        if lower.startswith("mem"):
            parts = line.split()
            if len(parts) >= 3:
                try:
                    total_mb = float(parts[1])
                    used_mb = float(parts[2])
                    pct = round(used_mb / total_mb * 100, 1) if total_mb else 0.0
                except ValueError:
                    total_mb, used_mb, pct = 0, 0, 0.0
                result["total_mb"] = total_mb
                result["used_mb"] = used_mb
                result["free_mb"] = float(parts[3]) if len(parts) > 3 else 0
                result["used_pct"] = pct
        if lower.startswith("swap"):
            parts = line.split()
            if len(parts) >= 3:
                try:
                    swap_total = float(parts[1])
                    swap_used = float(parts[2])
                    swap_pct = round(swap_used / swap_total * 100, 1) if swap_total else 0.0
                except ValueError:
                    swap_total, swap_used, swap_pct = 0, 0, 0.0
                result["swap_total_mb"] = swap_total
                result["swap_used_mb"] = swap_used
                result["swap_free_mb"] = float(parts[3]) if len(parts) > 3 else 0
                result["swap_pct"] = swap_pct
    return result


def _parse_df(raw: str) -> list[dict]:
    rows = []
    for line in raw.splitlines():
        if line.startswith("Filesystem") or not line.strip():
            continue
        parts = line.split()
        if len(parts) >= 6:
            pct_str = parts[4].replace("%", "")
            try:
                pct = int(pct_str)
            except ValueError:
                pct = 0
            rows.append({
                "filesystem": parts[0],
                "size":       parts[1],
                "used":       parts[2],
                "avail":      parts[3],
                "use_pct":    pct,
                "mount":      parts[5],
            })
    return rows


# ─── Anomaly detection ─────────────────────────────────────────────────────────

def _detect_anomalies(data: dict, config) -> list[str]:
    issues = []

    # ── Containers not running ────────────────────────────────────────────────
    for c in data["containers"]:
        status = c.get("status", "").lower()
        if "up" not in status:
            issues.append(f"ONES container '{c['name']}' is NOT running (status: {c['status']})")

    # ── High CPU containers (>100% = uses more than 1 core) ──────────────────
    for s in data["stats"]:
        if s.get("cpu_float", 0) > 200:
            issues.append(
                f"ONES container '{s['name']}' CPU at {s['cpu_perc']} — abnormally high"
            )

    # ── High memory containers ────────────────────────────────────────────────
    for s in data["stats"]:
        if s["mem_perc"] > config.DOCKER_MEMORY_WARNING_PERCENT:
            issues.append(
                f"ONES container '{s['name']}' memory at {s['mem_perc']:.1f}% "
                f"(usage: {s['mem_usage']}) — exceeds {config.DOCKER_MEMORY_WARNING_PERCENT}% threshold"
            )

    # ── Containers with restarts or OOM kills (from docker inspect) ──────────
    inspect_raw = data["raw"].get("docker_inspect", "")
    for line in inspect_raw.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3:
            name = parts[0].strip()
            try:
                restart_count = int(parts[1].strip())
            except ValueError:
                restart_count = 0
            oom_killed = parts[2].strip().lower() == "true" if len(parts) > 2 else False

            if restart_count > 0:
                issues.append(
                    f"ONES container '{name}' has restarted {restart_count} time(s)"
                )
            if oom_killed:
                issues.append(
                    f"ONES container '{name}' was OOM-killed by the kernel"
                )

    # ── Unhealthy containers (from docker health checks) ─────────────────────
    health_raw = data["raw"].get("docker_health", "")
    for line in health_raw.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            name = parts[0].strip()
            health = parts[1].strip().lower()
            if health == "unhealthy":
                issues.append(f"ONES container '{name}' health check status: unhealthy")

    # ── Host memory ───────────────────────────────────────────────────────────
    mem = data.get("memory", {})
    if mem and mem.get("used_pct", 0) > config.HOST_MEMORY_WARNING_PERCENT:
        issues.append(
            f"Host RAM at {mem['used_pct']}% "
            f"({mem.get('used_mb', '?')} MiB / {mem.get('total_mb', '?')} MiB used)"
        )

    # ── Swap exhaustion ───────────────────────────────────────────────────────
    swap_pct = mem.get("swap_pct", 0)
    if swap_pct > 90:
        issues.append(
            f"Swap at {swap_pct}% "
            f"({mem.get('swap_used_mb', '?')} MiB / {mem.get('swap_total_mb', '?')} MiB) — "
            f"risk of OOM kills"
        )

    # ── Disk usage ────────────────────────────────────────────────────────────
    for d in data["disk"]:
        if d["use_pct"] > config.HOST_DISK_WARNING_PERCENT:
            issues.append(
                f"Disk '{d['mount']}' at {d['use_pct']}% capacity "
                f"({d['used']} used of {d['size']})"
            )

    # ── Error keywords in container logs ──────────────────────────────────────
    critical_pattern = re.compile(r"\b(fatal|panic|oom|killed|crash|outofmemory)\b", re.IGNORECASE)
    for name, log_text in data["logs"].items():
        if not log_text.strip():
            continue
        critical_matches = critical_pattern.findall(log_text)
        if critical_matches:
            unique = list(set(m.lower() for m in critical_matches))
            issues.append(
                f"ONES container '{name}' logs contain critical keywords: {', '.join(unique)}"
            )

    return issues

    return issues
