async def test_ping(bridge, http):
    async with http.get(bridge.url + "/ping") as r:
        assert r.status == 200
