"""Recovery against a real, private SDK HTTP owner; never the installed authority."""

import asyncio
import json
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from mcp import types

from mempalace_tasks import discovery, stdio_frontend
from mempalace_tasks.client import TaskClientError
from mempalace_tasks.server_identity import InstanceIdentity
from portable_lifecycle_fixture import ROOT_TOKEN
from authority_fixture import create
from service_fixture import ServiceFixture, TOKEN
from test_stdio_frontend import GatewayService, wire


class FrontendRecoveryTests(unittest.TestCase):
    def run_gateway(self, server, scenario):
        connection = discovery.connect(server.config)

        async def run():
            gateway = stdio_frontend._Gateway(
                connection, 2, (connection.token, ROOT_TOKEN), root_token=ROOT_TOKEN)
            await scenario(gateway)

        asyncio.run(run())

    async def call(self, gateway, name="mptask_health", **arguments):
        return await gateway.exchange(types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name=name, arguments=arguments),
        ), types.CallToolResult)

    def test_timeout_does_not_disable_later_read_or_replay_ambiguous_write(self):
        with GatewayService() as server:
            async def scenario(gateway):
                server.delay = 3
                with self.assertRaises(TaskClientError) as caught:
                    await self.call(gateway, "mptask_future_write", command_id="once")
                self.assertEqual(caught.exception.code, "timeout")
                self.assertTrue(caught.exception.ambiguous)
                self.assertEqual(len(server.calls), 1)
                server.delay = 0
                result = await self.call(gateway, "mptask_outcome", command_id="once")
                self.assertEqual(wire(result), wire(server.result))
                requests = len(server.requests)
                for arguments in ({"command_id": "once"},
                                  {"command_id": "once", "changed": True}):
                    with self.assertRaises(TaskClientError):
                        await self.call(gateway, "mptask_future_write", **arguments)
                self.assertEqual(len(server.requests), requests)
                self.assertEqual(len(server.calls), 2)
                self.assertEqual(server.calls[1]["name"], "mptask_outcome")
                await self.call(gateway, "mptask_future_write", command_id="independent")
                self.assertEqual(len(server.calls), 3)

            self.run_gateway(server, scenario)

    def test_cancelled_write_cannot_be_resent(self):
        with GatewayService() as server:
            async def scenario(gateway):
                server.delay = 3
                task = asyncio.create_task(self.call(
                    gateway, "mptask_future_write", command_id="cancelled"))
                self.assertTrue(await asyncio.to_thread(server.started.wait, 5))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                server.delay = 0
                requests = len(server.requests)
                with self.assertRaises(TaskClientError):
                    await self.call(gateway, "mptask_future_write", command_id="cancelled")
                self.assertEqual(len(server.requests), requests)
                await self.call(gateway)
                self.assertEqual(len(server.calls), 2)

            self.run_gateway(server, scenario)

    def test_cancelled_handshake_requires_identity_proof_before_sending_bearer_again(self):
        with GatewayService() as server:
            async def scenario(gateway):
                server.initialize_delay = 3
                task = asyncio.create_task(self.call(gateway))
                self.assertTrue(await asyncio.to_thread(server.initialize_started.wait, 5))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(server.calls, [])
                server.initialize_delay = 0
                server.identity = InstanceIdentity(
                    server.identity.authority_id, str(uuid4()), server.identity.endpoint)
                requests = len(server.requests)
                with self.assertRaises(TaskClientError) as caught:
                    await self.call(gateway)
                self.assertEqual(caught.exception.code, "identity_mismatch")
                self.assertEqual(len(server.requests), requests)

            self.run_gateway(server, scenario)

    def test_recovery_rejects_replaced_owner_before_sending_bearer(self):
        with GatewayService() as server:
            async def scenario(gateway):
                server.delay = 3
                with self.assertRaises(TaskClientError):
                    await self.call(gateway)
                self.assertEqual(len(server.calls), 1)
                server.delay = 0
                server.identity = InstanceIdentity(
                    server.identity.authority_id, str(uuid4()), server.identity.endpoint)
                requests = len(server.requests)
                with self.assertRaises(TaskClientError) as caught:
                    await self.call(gateway)
                self.assertEqual(caught.exception.code, "identity_mismatch")
                self.assertEqual(len(server.requests), requests)
                with self.assertRaises(TaskClientError) as caught:
                    await self.call(gateway)
                self.assertEqual(caught.exception.code, "connection_closed")

            self.run_gateway(server, scenario)

    def test_security_and_protocol_failures_remain_terminal(self):
        for fault, value in (("status", 401), ("status", 403), ("status", 307),
                             ("raw_response", b"{"), ("rpc_error", True),
                             ("reflect", True),
                             ("extra_headers", {"mcp-session-id": "forbidden"})):
            with self.subTest(fault=fault, value=value), GatewayService() as server:
                async def scenario(gateway):
                    setattr(server, fault, value)
                    with self.assertRaises(TaskClientError):
                        await self.call(gateway)
                    requests = len(server.requests)
                    with self.assertRaises(TaskClientError) as caught:
                        await self.call(gateway)
                    self.assertEqual(caught.exception.code, "connection_closed")
                    self.assertEqual(len(server.requests), requests)

                self.run_gateway(server, scenario)

    def test_quarantine_capacity_blocks_new_writes_but_preserves_reads(self):
        with GatewayService() as server, patch.object(
                stdio_frontend, "MAX_UNCERTAIN_COMMANDS", 2, create=True):
            async def scenario(gateway):
                server.delay = 3
                for command_id in ("first", "second"):
                    with self.assertRaises(TaskClientError):
                        await self.call(gateway, "mptask_future_write", command_id=command_id)
                self.assertEqual(len(server.calls), 2)
                server.delay = 0
                requests = len(server.requests)
                with self.assertRaises(TaskClientError):
                    await self.call(gateway, "mptask_future_write", command_id="third")
                self.assertEqual(len(server.requests), requests)
                await self.call(gateway)
                self.assertEqual(len(server.calls), 3)

            self.run_gateway(server, scenario)

    def test_concurrent_duplicate_is_blocked_without_poisoning_other_requests(self):
        with GatewayService() as server:
            async def scenario(gateway):
                server.delay = 1
                results = await asyncio.gather(
                    self.call(gateway, "mptask_future_write", command_id="simultaneous"),
                    self.call(gateway, "mptask_future_write", command_id="simultaneous"),
                    return_exceptions=True)
                self.assertEqual(sum(isinstance(result, TaskClientError)
                                     for result in results), 1)
                server.delay = 0
                await self.call(gateway)
                self.assertEqual(len(server.calls), 2)

            self.run_gateway(server, scenario)

    def test_disconnect_allows_later_catalog_without_replaying_request(self):
        with GatewayService() as server:
            async def scenario(gateway):
                server.disconnect = True
                with self.assertRaises(TaskClientError) as caught:
                    await self.call(gateway)
                self.assertEqual(caught.exception.code, "transport_error")
                server.disconnect = False
                result = await gateway.exchange(
                    types.ListToolsRequest(method="tools/list"), types.ListToolsResult)
                self.assertEqual(result.nextCursor, "second")
                self.assertEqual(server.calls, [])
                self.assertEqual(sum(row.get("method") == "tools/call"
                                     for row in server.requests), 1)

            self.run_gateway(server, scenario)

    def test_committed_write_lost_response_is_resolved_without_second_commit(self):
        with ServiceFixture() as service:
            app = service.app
            committed = threading.Event()
            arguments = create()
            arguments.pop("operation")
            arguments["expected_epoch"] = service.epoch
            command_id = arguments["command_id"]

            async def intercept(scope, receive, send):
                async def observe(message):
                    body = message.get("body", b"")
                    if body and not committed.is_set():
                        result = json.loads(body).get("result", {}).get("structuredContent", {})
                        if result.get("command_id") == command_id and result.get("ok"):
                            committed.set()
                            await asyncio.sleep(3)
                    await send(message)
                await app(scope, receive, observe)

            service.app = intercept
            connection = discovery.connect(service.config)

            async def scenario():
                gateway = stdio_frontend._Gateway(
                    connection, 2, (connection.token, TOKEN), root_token=TOKEN)
                with self.assertRaises(TaskClientError) as caught:
                    await self.call(gateway, "mptask_create", **arguments)
                self.assertTrue(caught.exception.ambiguous)
                self.assertTrue(committed.is_set())
                outcome = await self.call(
                    gateway, "mptask_outcome", command_id=command_id, epoch_id=service.epoch)
                self.assertEqual(outcome.structuredContent["resolution"], "committed")
                before = service.authority.health()["domain_ordinal"]
                with self.assertRaises(TaskClientError):
                    await self.call(gateway, "mptask_create", **arguments)
                self.assertEqual(service.authority.health()["domain_ordinal"], before)

            asyncio.run(scenario())
