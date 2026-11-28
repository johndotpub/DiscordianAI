"""Discord bot manager class for handling bot lifecycle and events."""

import asyncio
import os
import signal
import sys
from typing import Any

import discord

from .discord_bot import set_activity_status
from .health_checks import APIHealthMonitor
from .message_router import handle_incoming_message, resolve_allowed_channel_names
from .rate_limits import MAINTENANCE_INTERVAL_SECONDS


class DiscordBotManager:
    """Manages Discord bot lifecycle, event registration, and state."""

    SHUTDOWN_TIMEOUT = 8.0

    def __init__(self, deps: dict[str, Any] | Any):
        """Initialize the bot manager with dependencies."""
        self.deps = deps
        self.bot = deps["bot"]
        self.logger = deps["logger"]
        self.config = deps["config"]
        self._shutdown_requested = False
        self._shutdown_task: asyncio.Task | None = None
        self._rate_limit_maintenance_handle: asyncio.TimerHandle | None = None
        self._running = False
        self._accepting_messages = True
        self._bot_loop: asyncio.AbstractEventLoop | None = None
        self.bot.discordian_gateway_connected = False

    def _rate_limit_window_seconds(self) -> int:
        """Return the configured rate-limit window, falling back to 60 seconds."""
        configured = self.deps.get("RATE_LIMIT_PER")
        if configured is None:
            configured = self.config.get("RATE_LIMIT_PER", 60)
        try:
            window = int(configured)
        except (TypeError, ValueError):
            window = 60
        return max(1, window)

    def _schedule_rate_limit_maintenance(self) -> None:
        """Schedule the next off-request stale-entry sweep."""
        rate_limiter = self.deps.get("rate_limiter")
        if rate_limiter is None or self._rate_limit_maintenance_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._rate_limit_maintenance_handle = loop.call_later(
            MAINTENANCE_INTERVAL_SECONDS,
            self._run_rate_limit_maintenance,
        )

    def _run_rate_limit_maintenance(self) -> None:
        """Run one stale-entry sweep and schedule the next one."""
        self._rate_limit_maintenance_handle = None
        if self._shutdown_requested:
            return

        rate_limiter = self.deps.get("rate_limiter")
        try:
            if rate_limiter is not None:
                rate_limiter.run_maintenance(self._rate_limit_window_seconds())
        except Exception:
            self.logger.exception("Rate limit maintenance failed")
        finally:
            self._schedule_rate_limit_maintenance()

    def _capture_loop(self):
        """Capture the running event loop from an async context."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        self._bot_loop = loop
        if self._shutdown_requested and self._shutdown_task is None:
            self._schedule_shutdown()

    def _schedule_shutdown(self):
        """Create the one shutdown task for this process."""
        if self._shutdown_task is not None:
            return
        self._shutdown_task = asyncio.create_task(self._shutdown_with_timeout())

    async def _shutdown_with_timeout(self):
        """Run graceful shutdown with a hard upper bound."""
        forced_exit = False
        try:
            await asyncio.wait_for(
                self.graceful_shutdown(),
                timeout=self.SHUTDOWN_TIMEOUT,
            )
        except TimeoutError:
            self.logger.error(  # noqa: TRY400 - the bound is the reported failure
                "Graceful shutdown timed out after %s seconds; forcing process exit",
                self.SHUTDOWN_TIMEOUT,
            )
            forced_exit = True
        except Exception as exc:  # noqa: BLE001 - any shutdown failure must end in a clean exit
            self.logger.error(  # noqa: TRY400 - the class name replaces the traceback
                "Graceful shutdown failed (%s); forcing process exit",
                type(exc).__name__,
            )
            forced_exit = True
        if forced_exit:
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(0)

    def register_events(self):
        """Register all Discord event handlers."""

        @self.bot.event
        async def setup_hook():
            self._capture_loop()
            # Serve /health/live while login and the initial gateway
            # connection are still in progress; /health/ready stays 503 until
            # on_ready records a connected gateway.
            health_server = self.deps.get("health_server")
            if health_server:
                await health_server.start()

        @self.bot.event
        async def on_ready():
            self._capture_loop()
            self._record_gateway_state(True)
            self.logger.info(
                "Bot logged in as %s (ID: %s)",
                self.bot.user.name,
                self.bot.user.id,
            )
            self.logger.info("Connected to %d servers", len(self.bot.guilds))
            resolve_allowed_channel_names(self.bot, self.deps, self.logger)

            # Set presence
            activity = set_activity_status(
                self.deps["ACTIVITY_TYPE"],
                self.deps["ACTIVITY_STATUS"],
            )
            await self.bot.change_presence(
                activity=activity,
                status=discord.Status(self.deps["BOT_PRESENCE"]),
            )

            # Schedule health checks
            self.logger.info("Initiating health monitoring")
            health_monitor = APIHealthMonitor()
            clients_for_health_check = {
                "openai": self.deps.get("client"),
                "perplexity": self.deps.get("perplexity_client"),
            }
            self.deps["_health_task"] = asyncio.create_task(
                health_monitor.run_all_health_checks(clients_for_health_check, self.config),
            )
            self._schedule_rate_limit_maintenance()
            self.logger.info("Bot ready to process messages")

        @self.bot.event
        async def on_message(message: discord.Message):
            if not self._accepting_messages:
                return
            # Handled by message router
            await handle_incoming_message(message, self.deps, self.bot)

        @self.bot.event
        async def on_disconnect():
            self._record_gateway_state(False)
            self.logger.warning("Bot disconnected from Discord")

        @self.bot.event
        async def on_resumed():
            self._record_gateway_state(True)
            self.logger.info("Bot connection resumed")

    def _record_gateway_state(self, connected: bool) -> None:
        """Publish the gateway connection state for the health endpoint."""
        self.bot.discordian_gateway_connected = connected

    async def _close_step(self, label: str, closer) -> None:
        """Run one shutdown closer; one failure must not skip the later closers."""
        try:
            await closer()
        except Exception as exc:  # noqa: BLE001 - the remaining closers must still run
            self.logger.error(  # noqa: TRY400 - the class name replaces the traceback
                "%s close failed (%s); continuing shutdown",
                label,
                type(exc).__name__,
            )
        else:
            self.logger.info("%s closed", label)

    async def _close_cached_routers(self) -> None:
        """Close fallback routers cached for direct callers."""
        from . import smart_orchestrator  # noqa: PLC0415 - lazy shutdown import

        await self._close_step(
            "Cached fallback routers",
            smart_orchestrator.close_default_routers,
        )

    async def _stop_health_task(self) -> None:
        """Cancel and await the health-monitor task when on_ready created one."""
        health_task = self.deps.get("_health_task")
        if health_task is None:
            return
        if not health_task.done():
            health_task.cancel()

        try:
            await health_task
        except asyncio.CancelledError:
            self.logger.info("Health monitoring task cancelled")
        except Exception:
            self.logger.exception("Health monitoring task raised during shutdown")
        else:
            self.logger.info("Health monitoring task completed")

    async def _close_connection_pools(self) -> None:
        """Close provider pools; one failure must not skip the later closers."""
        if "connection_pool_manager" not in self.deps:
            return
        pool_manager = self.deps["connection_pool_manager"]
        if not hasattr(pool_manager, "close_all"):
            return

        await self._close_step("Connection pools", pool_manager.close_all)

    async def graceful_shutdown(self):
        """Perform graceful shutdown of the bot and cleanup resources.

        Discord is closed last. Closing it first lets ``Client.run`` finish and
        cancel this task before the provider pools and the router client close,
        which leaks their HTTP connections on a normal shutdown.
        """
        self.logger.info("Initiating graceful shutdown")
        self._accepting_messages = False

        if self._rate_limit_maintenance_handle is not None:
            self._rate_limit_maintenance_handle.cancel()
            self._rate_limit_maintenance_handle = None

        # Stop health probes before the components they observe go away.
        health_server = self.deps.get("health_server")
        if health_server:
            await health_server.stop()

        await self._stop_health_task()
        await self._close_connection_pools()

        router = self.deps.get("router")
        if router is not None and hasattr(router, "aclose"):
            await self._close_step("Router HTTP client", router.aclose)

        await self._close_cached_routers()

        if not self.bot.is_closed():
            await self.bot.close()
            self.logger.info("Discord connection closed")

    def setup_signal_handlers(self):
        """Set up signal handlers for graceful shutdown."""
        self._capture_loop()

        def signal_handler(signum, _frame):
            if self._shutdown_requested:
                return

            self._shutdown_requested = True
            self.logger.info("Received signal %s, shutting down", signum)

            loop = self._bot_loop
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None

            if loop is None or loop.is_closed():
                loop = running_loop
            if loop is None or loop.is_closed():
                self.logger.warning(
                    "Bot loop unavailable; shutdown will run once the loop is captured"
                )
                return

            if running_loop is loop:
                self._schedule_shutdown()
            loop.call_soon_threadsafe(self._schedule_shutdown)

        signal.signal(signal.SIGTERM, signal_handler)
        signal.signal(signal.SIGINT, signal_handler)

    def run(self):
        """Start the bot."""
        if self._running:
            self.logger.error("Bot manager run() called while already running")
            return

        self.register_events()
        self.setup_signal_handlers()
        try:
            self._running = True
            self.bot.run(self.deps["DISCORD_TOKEN"], log_handler=None)
        except KeyboardInterrupt:
            if not self._shutdown_requested:
                self.logger.info("Bot interrupted by user, shutting down")
            self._shutdown_requested = True
            loop = self._bot_loop
            if loop is not None and not loop.is_closed():
                if loop.is_running():
                    self.logger.warning("Bot loop still running; scheduling graceful shutdown")
                    loop.call_soon_threadsafe(self._schedule_shutdown)
                else:
                    loop.run_until_complete(self._shutdown_with_timeout())
            else:
                self.logger.warning("Bot loop unavailable; creating fallback shutdown loop")
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    loop.run_until_complete(self._shutdown_with_timeout())
                finally:
                    loop.close()
        finally:
            self._running = False
