from datetime import timedelta
import logging
import os
import platform
import socket

import aiohttp
import psutil

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DOMAIN, UPDATE_INTERVAL_SECONDS

_LOGGER = logging.getLogger(__name__)


def _get_supervisor_socket() -> str | None:
    """Returnerar sökvägen till Supervisor Unix-socket om den finns."""
    socket_path = os.environ.get("SUPERVISOR_SOCKET")
    if socket_path and os.path.exists(socket_path):
        return socket_path
    if os.path.exists("/run/supervisor.sock"):
        return "/run/supervisor.sock"
    return None


def _get_supervisor_data_path() -> str | None:
    """Hämtar den faktiska databanan för Supervisor från container-monteringen."""
    try:
        if os.path.exists("/proc/self/mountinfo"):
            with open("/proc/self/mountinfo", "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 5 and parts[4] == "/config":
                        host_path = parts[3]
                        if host_path.endswith("/homeassistant"):
                            return host_path[:-14]
                        return host_path
    except Exception:
        pass
    return None


def _get_primary_ipv4():
    try:
        for ifname, addrs in psutil.net_if_addrs().items():
            for addr in addrs:
                if getattr(addr, "family", None) == socket.AF_INET:
                    ip = getattr(addr, "address", None)
                    if ip and not ip.startswith("127."):
                        return ip
    except Exception:
        return None
    return None


async def _supervisor_get_json(session, base_url, path, headers=None):
    url = base_url + path
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            if isinstance(data, dict) and "data" in data:
                return data.get("data")
            return data
    except Exception:
        return None


def _extract_docker_version(info_obj, host_obj):
    candidates = []

    if isinstance(info_obj, dict):
        candidates.append(info_obj.get("docker"))
        candidates.append(info_obj.get("docker_version"))
        candidates.append(info_obj.get("container_engine"))
        docker_obj = info_obj.get("docker")
        if isinstance(docker_obj, dict):
            candidates.append(docker_obj.get("version"))

    if isinstance(host_obj, dict):
        candidates.append(host_obj.get("docker"))
        candidates.append(host_obj.get("docker_version"))
        docker_obj = host_obj.get("docker")
        if isinstance(docker_obj, dict):
            candidates.append(docker_obj.get("version"))

    for c in candidates:
        if isinstance(c, str) and c.strip():
            return c.strip()

    return None


class SystemOverviewCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant):
        psutil.cpu_percent(interval=None)
        self._session = async_get_clientsession(hass)
        super().__init__(
            hass=hass,
            logger=_LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS),
        )

    async def _async_update_data(self):
        cpu_percent = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory()
        disk = psutil.disk_usage("/")
        ip4 = _get_primary_ipv4()

        host_os = await self.hass.async_add_executor_job(platform.platform)

        socket_path = _get_supervisor_socket()
        token = None if socket_path else os.environ.get("SUPERVISOR_TOKEN")

        supervisor_core_info = None
        supervisor_info = None
        supervisor_system_info = None
        host_info = None
        core_stats = None
        supervisor_stats = None

        if socket_path:
            connector = aiohttp.UnixConnector(path=socket_path)
            async with aiohttp.ClientSession(connector=connector) as sock_session:
                supervisor_core_info = await _supervisor_get_json(sock_session, "http://localhost", "/core/info")
                supervisor_info = await _supervisor_get_json(sock_session, "http://localhost", "/supervisor/info")
                supervisor_system_info = await _supervisor_get_json(sock_session, "http://localhost", "/info")
                host_info = await _supervisor_get_json(sock_session, "http://localhost", "/host/info")
                core_stats = await _supervisor_get_json(sock_session, "http://localhost", "/core/stats")
                supervisor_stats = await _supervisor_get_json(sock_session, "http://localhost", "/supervisor/stats")
        elif token:
            headers = {"Authorization": "Bearer " + token}
            supervisor_core_info = await _supervisor_get_json(self._session, "http://supervisor", "/core/info", headers)
            supervisor_info = await _supervisor_get_json(self._session, "http://supervisor", "/supervisor/info", headers)
            supervisor_system_info = await _supervisor_get_json(self._session, "http://supervisor", "/info", headers)
            host_info = await _supervisor_get_json(self._session, "http://supervisor", "/host/info", headers)
            core_stats = await _supervisor_get_json(self._session, "http://supervisor", "/core/stats", headers)
            supervisor_stats = await _supervisor_get_json(self._session, "http://supervisor", "/supervisor/stats", headers)

        docker_version = _extract_docker_version(supervisor_system_info, host_info)

        # Läs ut den faktiska databanan dynamiskt
        data_path = await self.hass.async_add_executor_job(_get_supervisor_data_path)

        # Stoppa in data_path i supervisor_info så sensor.py hittar den
        if isinstance(supervisor_info, dict) and data_path:
            supervisor_info["data_path"] = data_path

        return {
            "core": {
                "version": HA_VERSION,
            },
            "host": {
                "hostname": socket.gethostname(),
                "ip_address": ip4,
                "os": host_os,
                "cpu_percent": cpu_percent,
                "memory_percent": mem.percent,
                "disk_used_percent": disk.percent,
                "docker_version": docker_version,
            },
            "urls": {
                "internal_url": self.hass.config.internal_url,
                "external_url": self.hass.config.external_url,
            },
            "supervisor": {
                "available": bool(socket_path or token),
                "data_path": data_path,
                "core_info": supervisor_core_info,
                "supervisor_info": supervisor_info,
                "system_info": supervisor_system_info,
                "host_info": host_info,
                "core_stats": core_stats,
                "supervisor_stats": supervisor_stats,
            },
        }


LOG_PROVIDERS = [
    "supervisor",
    "core",
    "host",
    "dns",
    "audio",
    "multicast",
]

DEFAULT_LOG_PROVIDER = "supervisor"
DEFAULT_LOG_LINES = 400


def _tail_lines(text, max_lines, max_chars=12000):
    if not isinstance(text, str):
        return ""
    lines = text.splitlines()
    if len(lines) > max_lines:
        text = "\n".join(lines[-max_lines:])
    if len(text) > max_chars:
        text = text[-max_chars:]
    return text


async def _supervisor_get_text(session, base_url, path, headers=None):
    url = base_url + path
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status != 200:
                return None
            return await resp.text()
    except Exception:
        return None


class SystemOverviewLogsCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant):
        self._session = async_get_clientsession(hass)
        self.provider = DEFAULT_LOG_PROVIDER
        self.lines = DEFAULT_LOG_LINES
        super().__init__(
            hass=hass,
            logger=_LOGGER,
            name=DOMAIN + "_logs",
            update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS),
        )

    async def _async_update_data(self):
        socket_path = _get_supervisor_socket()
        token = None if socket_path else os.environ.get("SUPERVISOR_TOKEN")

        if not socket_path and not token:
            return {
                "available": False,
                "provider": self.provider,
                "text": "",
                "error": "SUPERVISOR_SOCKET is not set",
            }

        if socket_path:
            connector = aiohttp.UnixConnector(path=socket_path)
            async with aiohttp.ClientSession(connector=connector) as sock_session:
                text = await _supervisor_get_text(sock_session, "http://localhost", "/" + self.provider + "/logs/latest")
                if text is None:
                    text = await _supervisor_get_text(sock_session, "http://localhost", "/" + self.provider + "/logs")
        else:
            headers = {"Authorization": "Bearer " + token}
            text = await _supervisor_get_text(self._session, "http://supervisor", "/" + self.provider + "/logs/latest", headers)
            if text is None:
                text = await _supervisor_get_text(self._session, "http://supervisor", "/" + self.provider + "/logs", headers)

        if text is None:
            return {
                "available": True,
                "provider": self.provider,
                "text": "",
                "error": "Failed to fetch logs",
            }

        return {
            "available": True,
            "provider": self.provider,
            "text": _tail_lines(text, self.lines),
            "error": None,
        }

    async def async_update_logs(self, provider=None, lines=None):
        if isinstance(provider, str) and provider:
            self.provider = provider
        if isinstance(lines, int) and lines > 0:
            self.lines = lines
        await self.async_request_refresh()
