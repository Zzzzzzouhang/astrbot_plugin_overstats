"""插件侧图片静态服务：把内存里的图片暴露成公网可 GET 的短链。

存在意义：QQ 开放接口 `POST /v2/groups/{group_openid}/files` 支持以 `url` 上传
（由平台自行下载转存），但 AstrBot 的 QQ 官方适配器在图片分支写死了
`file_data`(base64)，无法透传 url。本服务负责提供「QQ 服务器可访问的图片直链」，
配合 `qq_url_sender` 直接调官方接口完成 URL 直传。

设计约束：
- 只服务白名单文件名（uuid hex + 图片后缀），杜绝路径穿越与目录遍历；
- 图片以原子写落盘（tmp + os.replace），避免 QQ 拉到半截文件；
- 链接按 TTL 过期，`publish` 时顺带清理，无需常驻清理任务；
- 公网地址优先取配置，其次自动探测出口 IP 兜底。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
import time
import uuid
from pathlib import Path

import aiohttp
from aiohttp import web

logger = logging.getLogger("astrbot")

# 只放行本服务自己生成的文件名：32 位 uuid hex + 图片后缀
_NAME_RE = re.compile(r"^[0-9a-f]{32}\.(?:png|jpg|jpeg)$")

# 公网出口 IP 探测端点：依次尝试，任一成功即返回
_PUBLIC_IP_ENDPOINTS = (
    "https://api.ipify.org",
    "https://ifconfig.me/ip",
    "https://ip.3322.net",
)


def _write_atomic(path: Path, data: bytes) -> None:
    """先写临时文件再 os.replace 原子替换（同 main.py 的图片落盘策略）。"""
    tmp = path.with_suffix(path.suffix + f".{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _lan_ip() -> str:
    """取本机出口内网地址（UDP connect 不实际发包，仅用于选路）。"""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("10.255.255.255", 1))
            return sock.getsockname()[0]
        finally:
            sock.close()
    except OSError:
        return ""


class MediaURLServer:
    """极简静态图片服务：GET /media/{name} -> image/png。"""

    def __init__(
        self,
        root: Path | str,
        *,
        host: str = "0.0.0.0",
        port: int = 18357,
        public_base: str = "",
        ttl: int = 900,
        auto_detect_ip: bool = True,
    ) -> None:
        self._root = Path(root)
        self._host = host or "0.0.0.0"
        self._port = int(port)
        self._ttl = max(60, int(ttl))
        self._auto_detect_ip = bool(auto_detect_ip)
        self.public_base = (public_base or "").strip().rstrip("/")
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        # 端口被旧实例占用且旧实例仍在服务同一 media 目录时置 True：本实例不再监听，
        # 只负责落盘与生成 URL（插件热重载期间 terminate 未执行/未完成时的兜底）。
        self._reused_external = False
        self._lock = asyncio.Lock()
        self._last_prune = 0.0

    # ── 生命周期 ──────────────────────────────────────────────

    @property
    def running(self) -> bool:
        return self._runner is not None or self._reused_external

    async def start(self) -> str:
        """启动服务并返回公网基地址；返回空串表示公网地址不可得。"""
        async with self._lock:
            if self._runner is not None or self._reused_external:
                if not self.public_base:
                    self.public_base = await self._detect_base()
                return self.public_base
            await asyncio.to_thread(self._root.mkdir, parents=True, exist_ok=True)
            app = web.Application()
            app.router.add_get("/media/{name}", self._handle_get)
            # shutdown_timeout=2：插件卸载时不等待在途下载（默认 60s 会让端口迟迟不释放）
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
            await runner.setup()
            site = web.TCPSite(runner, self._host, self._port, reuse_address=True)
            try:
                await site.start()
            except OSError as exc:
                await runner.cleanup()
                # 端口被占用（典型：插件热重载，旧实例的 terminate 未执行或未完成）。
                # 旧实例服务的是同一 media 目录，直接复用即可，不必让新实例启动失败。
                if await self._probe_existing_server():
                    self._reused_external = True
                    if not self.public_base:
                        self.public_base = await self._detect_base()
                    logger.warning(
                        "[Overstats] 图片直传端口 %s:%s 已被占用，复用既有实例（不再监听）",
                        self._host,
                        self._port,
                    )
                    return self.public_base
                raise RuntimeError(
                    f"监听 {self._host}:{self._port} 失败（端口被占用或无权限）: {exc}"
                ) from exc
            self._runner, self._site = runner, site
            if not self.public_base:
                self.public_base = await self._detect_base()
            logger.info(
                "[Overstats] 图片直传服务已启动: %s -> %s (public_base=%s)",
                f"{self._host}:{self._port}",
                self._root,
                self.public_base or "<未探测到公网地址>",
            )
            return self.public_base

    async def stop(self) -> None:
        async with self._lock:
            runner = self._runner
            self._runner = None
            self._site = None
            self._reused_external = False
        if runner is not None:
            try:
                await runner.cleanup()
                logger.info("[Overstats] 图片直传服务已停止")
            except Exception as exc:
                # 停止失败不能让 terminate 中断——否则后续资源清理与端口释放全被跳过
                logger.warning("[Overstats] 图片直传服务停止异常: %s", exc)

    async def _probe_existing_server(self) -> bool:
        """端口上是否已有同款静态服务在跑：命中 404（服务在但文件不存在）即视为在跑。"""
        host = "127.0.0.1" if self._host in ("0.0.0.0", "", "::") else self._host
        url = f"http://{host}:{self._port}/media/{'0' * 32}.png"
        timeout = aiohttp.ClientTimeout(total=1.5)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    return resp.status == 404
        except Exception:
            return False

    # ── 发布 ──────────────────────────────────────────────────

    async def publish(self, data: bytes, suffix: str = ".png") -> str:
        """落盘并返回公网 URL；空串表示不可用（无数据 / 无公网地址）。"""
        if not data:
            return ""
        base = await self.start()
        if not base:
            return ""
        name = f"{uuid.uuid4().hex}{suffix}"
        await asyncio.to_thread(_write_atomic, self._root / name, data)
        now = time.monotonic()
        if now - self._last_prune > 60:
            self._last_prune = now
            await asyncio.to_thread(self._prune_sync)
        return f"{base}/media/{name}"

    async def discard(self, url: str) -> None:
        """投递成功后立即删除已发布的文件（不保留到 TTL）。

        安全性：QQ `/files` 接口以 url 上传时会同步下载并返回 file_info，调用返回即
        代表平台侧已取到文件；此后消息只引用 media id，不再回源该链接。
        链接只取最后一段文件名并校验白名单，非法输入直接忽略。
        """
        name = str(url or "").rstrip("/").rsplit("/", 1)[-1]
        if not _NAME_RE.match(name):
            return
        try:
            await asyncio.to_thread((self._root / name).unlink, missing_ok=True)
        except OSError as exc:
            logger.debug("[Overstats] 删除已投递图片失败: %s (%s)", name, exc)

    # ── 内部 ──────────────────────────────────────────────────

    async def _handle_get(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info.get("name", "")
        if not _NAME_RE.match(name):
            raise web.HTTPNotFound()
        path = self._root / name
        if not path.is_file():
            raise web.HTTPNotFound()
        resp = web.FileResponse(path)
        resp.headers["Cache-Control"] = f"public, max-age={self._ttl}"
        return resp

    async def _detect_base(self) -> str:
        ip = ""
        if self._auto_detect_ip:
            ip = await self._detect_public_ip() or _lan_ip()
        if not ip:
            return ""
        return f"http://{ip}:{self._port}"

    async def _detect_public_ip(self) -> str:
        timeout = aiohttp.ClientTimeout(total=4)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for endpoint in _PUBLIC_IP_ENDPOINTS:
                    try:
                        async with session.get(endpoint) as resp:
                            if resp.status != 200:
                                continue
                            text = (await resp.text()).strip()
                            if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", text):
                                return text
                    except Exception:
                        continue
        except Exception as exc:
            logger.debug("[Overstats] 公网 IP 探测失败: %s", exc)
        return ""

    def _prune_sync(self) -> None:
        """清理过期图片文件。

        保留时长取 max(ttl, 300s)：TTL 配得过小时，QQ 可能还在下载就被删掉，
        表现为「链接 404 / 上传超时」。300s 下限覆盖 QQ 侧拉取与重试的窗口。
        """
        keep_seconds = max(self._ttl, 300)
        now = time.time()
        try:
            for entry in self._root.iterdir():
                try:
                    if entry.is_file() and (now - entry.stat().st_mtime) > keep_seconds:
                        entry.unlink(missing_ok=True)
                except OSError:
                    continue
        except OSError:
            pass
