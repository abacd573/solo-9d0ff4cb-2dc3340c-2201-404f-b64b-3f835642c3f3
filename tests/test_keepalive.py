"""映射空闲超时、保活排程与报文协议的纯逻辑单测（假时钟，不碰 socket）。"""

import unittest

from app import ka_protocol as KP
from app.keepalive import (
    MappingStore,
    keepalive_gap,
    should_send_keepalive,
)


class MappingStoreTests(unittest.TestCase):
    def make_store(self, idle=2.0):
        ports = iter(range(41000, 41100))
        return MappingStore(idle_timeout_s=idle, port_factory=lambda gen: next(ports))

    def test_first_business_creates_mapping_and_renews(self):
        store = self.make_store(idle=2.0)
        term = ("127.0.0.1", 5555)
        m, created = store.on_business(term, now=10.0)
        self.assertTrue(created)
        self.assertEqual(m.generation, 1)
        self.assertEqual(m.last_activity_at, 10.0)
        m2, created2 = store.on_business(term, now=11.0)
        self.assertFalse(created2)
        self.assertIs(m, m2)
        self.assertEqual(m.business_received, 2)
        self.assertEqual(store.created, 1)
        self.assertEqual(store.rebuilds, 0)

    def test_keepalive_extends_lifetime_but_never_creates(self):
        store = self.make_store(idle=2.0)
        term = ("127.0.0.1", 5555)
        # 没有业务包时，保活不建立映射
        self.assertIsNone(store.on_keepalive(term, now=1.0))
        self.assertEqual(store.created, 0)
        self.assertEqual(store.orphan_keepalives, 1)

        m, _ = store.on_business(term, now=10.0)
        ka = store.on_keepalive(term, now=11.5)
        self.assertIs(m, ka)
        self.assertEqual(m.keepalives_received, 1)
        self.assertEqual(m.last_activity_at, 11.5)
        # 11.5 续期后，到 13.0 仍有效（若只靠 10.0 的业务包，13.0 已到期）
        self.assertTrue(m.is_active(13.0))

    def test_expiry_is_strictly_idle_based(self):
        store = self.make_store(idle=2.0)
        term = ("127.0.0.1", 5555)
        m, _ = store.on_business(term, now=10.0)
        self.assertTrue(m.is_active(11.99))
        self.assertFalse(m.is_active(12.0))
        self.assertEqual(store.expire_due(now=11.5), [])
        expired = store.expire_due(now=12.2)
        self.assertEqual(expired, [m])
        self.assertEqual(m.expired_at, 12.0)  # 名义到期时刻 = 最近活动 + 时限
        self.assertEqual(store.expired, 1)
        # 已标记到期后不会重复计数
        self.assertEqual(store.expire_due(now=13.0), [])

    def test_expired_mapping_does_not_renew(self):
        store = self.make_store(idle=2.0)
        term = ("127.0.0.1", 5555)
        m, _ = store.on_business(term, now=10.0)
        store.expire_due(now=12.1)
        self.assertFalse(m.is_active(12.1))
        # 已到期后同一地址的业务包要新建映射，而不是让旧映射“复活”
        m2, created = store.on_business(term, now=12.2)
        self.assertTrue(created)
        self.assertEqual(m2.generation, 2)
        self.assertEqual(store.rebuilds, 1)

    def test_rebuild_on_new_terminal_port(self):
        store = self.make_store(idle=2.0)
        old = ("127.0.0.1", 5555)
        new = ("127.0.0.1", 6666)
        m1, _ = store.on_business(old, now=10.0)
        store.expire_due(now=12.5)
        m2, created = store.on_business(new, now=13.0)
        self.assertTrue(created)
        self.assertEqual(m2.generation, 2)
        self.assertNotEqual(m2.mapping_port, m1.mapping_port)
        self.assertEqual(store.rebuilds, 1)
        self.assertEqual(store.previous(), m1)
        self.assertEqual(store.latest(), m2)
        # 旧映射的探测目标按端口仍可定位，但已失效
        self.assertIs(store.find_by_port(m1.mapping_port), m1)
        self.assertFalse(store.find_by_port(m1.mapping_port).is_active(13.0))
        self.assertTrue(store.find_by_port(m2.mapping_port).is_active(13.0))

    def test_keepalive_after_expiry_is_orphan(self):
        store = self.make_store(idle=2.0)
        term = ("127.0.0.1", 5555)
        store.on_business(term, now=10.0)
        store.expire_due(now=12.1)
        self.assertIsNone(store.on_keepalive(term, now=12.2))
        self.assertEqual(store.orphan_keepalives, 1)

    def test_old_terminal_port_cannot_renew_new_mapping(self):
        store = self.make_store(idle=2.0)
        old = ("127.0.0.1", 5555)
        new = ("127.0.0.1", 6666)
        store.on_business(old, now=10.0)
        store.on_business(new, now=15.0)   # 旧映射早已过期
        self.assertIsNone(store.on_keepalive(old, now=16.0))
        self.assertIs(store.on_keepalive(new, now=16.0),
                      store.latest())


class KeepaliveScheduleTests(unittest.TestCase):
    def test_fixed_gap_is_interval(self):
        self.assertAlmostEqual(keepalive_gap("fixed", 1.0, 3.0, 0.5), 1.0)

    def test_deferred_gap_is_timeout_minus_lead(self):
        self.assertAlmostEqual(keepalive_gap("deferred", 1.0, 3.0, 0.5), 2.5)

    def test_deferred_is_later_than_fixed(self):
        self.assertGreater(keepalive_gap("deferred", 0.5, 3.0, 0.5),
                           keepalive_gap("fixed", 0.5, 3.0, 0.5))

    def test_gap_has_minimum(self):
        self.assertGreaterEqual(keepalive_gap("deferred", 1.0, 0.2, 0.15), 0.15)

    def test_should_send_only_when_silent_and_mapping_exists(self):
        # 没有映射时即使久静默也不发
        self.assertFalse(should_send_keepalive(10.0, None, 1.0, 3.0, False))
        self.assertFalse(should_send_keepalive(10.0, 5.0, 1.0, 3.0, False))
        # 静默未到间隔不发
        self.assertFalse(should_send_keepalive(10.4, 10.0, 1.0, 3.0, True))
        # 静默达到间隔发
        self.assertTrue(should_send_keepalive(11.0, 10.0, 1.0, 3.0, True))
        # 静默已达/超过空闲时限：映射大概率已到期，不再补发
        self.assertFalse(should_send_keepalive(13.0, 10.0, 1.0, 3.0, True))

    def test_deferred_sends_near_expiry_not_immediately(self):
        lead = 0.5
        idle = 3.0
        gap = keepalive_gap("deferred", 1.0, idle, lead)
        self.assertAlmostEqual(gap, idle - lead)
        # 静默 1s（固定周期早该发了）时，deferred 仍按兵不动
        self.assertFalse(should_send_keepalive(1.0, 0.0, gap, idle, True))
        # 静默到接近到期才发
        self.assertTrue(should_send_keepalive(idle - lead, 0.0, gap, idle, True))


class DrillProtocolTests(unittest.TestCase):
    def test_uplink_roundtrip_and_kind(self):
        pkt = KP.encode_uplink(123, 7, KP.KIND_KEEPALIVE, body_len=20)
        d = KP.decode_uplink(pkt)
        self.assertEqual(d["drill_id"], 123)
        self.assertEqual(d["seq"], 7)
        self.assertEqual(d["kind"], KP.KIND_KEEPALIVE)
        self.assertEqual(d["total_len"], KP.UPLINK_HEADER_SIZE + 20)
        pkt2 = KP.encode_uplink(123, 8, KP.KIND_SERVICE, body_len=0)
        self.assertEqual(KP.decode_uplink(pkt2)["kind"], KP.KIND_SERVICE)

    def test_bad_uplink_rejected(self):
        self.assertIsNone(KP.decode_uplink(b"XXXX" + b"\x00" * 30))
        self.assertIsNone(KP.decode_uplink(b"UPLK"))  # 太短
        bad = bytearray(KP.encode_uplink(1, 1, KP.KIND_SERVICE))
        bad[5] = 9  # 非法 kind
        self.assertIsNone(KP.decode_uplink(bytes(bad)))

    def test_probe_roundtrip(self):
        pkt = KP.encode_probe(42, 99, body_len=10)
        d = KP.decode_probe(pkt)
        self.assertEqual(d["drill_id"], 42)
        self.assertEqual(d["probe_id"], 99)
        self.assertEqual(d["total_len"], KP.PROBE_HEADER_SIZE + 10)
        self.assertIsNone(KP.decode_probe(b"PRB1" + b"\x00" * 5))
        self.assertIsNone(KP.decode_probe(b"NOPE" + b"\x00" * 30))


if __name__ == "__main__":
    unittest.main(verbosity=2)
