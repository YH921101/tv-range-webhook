"""Verify actual Execute Webhook response shapes produce usable guild URLs."""
import unittest
from unittest.mock import patch
import httpx
from app import config, discord


class WebhookLinkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        discord._WEBHOOK_GUILDS.clear()

    async def asyncTearDown(self):
        discord._WEBHOOK_GUILDS.clear()

    async def test_missing_guild_uses_webhook_metadata_and_caches_it(self):
        calls=[]
        def handler(request):
            calls.append(request.method)
            if request.method=='GET':
                return httpx.Response(200,json={'guild_id':'111','channel_id':'222'})
            return httpx.Response(200,json={'id':'333','channel_id':'222'})
        client_class=httpx.AsyncClient
        def client(**kwargs):
            return client_class(transport=httpx.MockTransport(handler),**kwargs)
        with patch.object(discord.httpx,'AsyncClient',side_effect=client), \
             patch.object(config,'DISCORD_SEND_SPACING_SECONDS',0):
            first=await discord.post('https://discord.com/api/webhooks/777/test-token','one')
            second=await discord.post('https://discord.com/api/webhooks/777/test-token','two')
        self.assertEqual(first,'https://discord.com/channels/111/222/333')
        self.assertEqual(second,first)
        self.assertEqual(calls.count('GET'),1)
        self.assertEqual(calls.count('POST'),2)

    async def test_message_with_guild_needs_no_extra_metadata_request(self):
        calls=[]
        def handler(request):
            calls.append(request.method)
            return httpx.Response(200,json={'id':'333','channel_id':'222','guild_id':'111'})
        client_class=httpx.AsyncClient
        with patch.object(discord.httpx,'AsyncClient',side_effect=lambda **kw: client_class(transport=httpx.MockTransport(handler),**kw)), \
             patch.object(config,'DISCORD_SEND_SPACING_SECONDS',0):
            url=await discord.post('https://discord.com/api/webhooks/777/test-token','one')
        self.assertEqual(url,'https://discord.com/channels/111/222/333')
        self.assertEqual(calls,['POST'])
