#!/usr/bin/env python3
"""Контракт автопереключения. Запуск: python3 tests/bot_failover_test.py

Ни сети, ни узла: CLI и пробы подменены. Проверяется то, что дороже всего
ошибиться, — когда переключаться и когда не надо.
"""

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bot"))

from groxy_bot.cli import EXIT_BUSY, EXIT_NO_PATH, CliError, PortalInfo, PortalLink, Snapshot  # noqa: E402
from groxy_bot.failover import Failover, FailoverPolicy  # noqa: E402

NOW = 1_800_000_000
POLICY = FailoverPolicy()

passed = 0
failed = 0


def check(what, want, got):
    global passed, failed
    if want == got:
        print(f"  ok   {what}")
        passed += 1
    else:
        print(f"  FAIL {what}: ожидалось {want!r}, получено {got!r}")
        failed += 1


def snapshot(handshake, name="nether"):
    portal = (
        None
        if name is None
        else PortalLink(
            name=name,
            endpoint="198.51.100.10:51901",
            latest_handshake=handshake,
            rx=0,
            tx=0,
            tunnel_address="10.77.77.1",
        )
    )
    return Snapshot(generated_at=NOW, portal=portal, clients=())


class FakeGroxy:
    def __init__(self, portals=None, fail_switch=False, repick=None, deaf=()):
        self.portals = portals if portals is not None else [
            PortalInfo("nether", True, "198.51.100.10", 51901, "10.77.77.1"),
            PortalInfo("sweden", False, "203.0.113.20", 51902, "10.77.77.1"),
        ]
        self.switched = []
        self.fail_switch = fail_switch
        # Чем кончается подбор порта: число, None (туннель жив) или ошибка.
        # По умолчанию рабочего порта нет — как при честно упавшем портале.
        self.repick = CliError("нет порта", EXIT_NO_PATH, "") if repick is None else repick
        self.repicked = 0
        self.deaf = set(deaf)  # порталы, до которых туннель не проходит
        self.probed = []

    def list_portals(self):
        return tuple(self.portals)

    def use_portal(self, name, force=False):
        if self.fail_switch:
            raise CliError("не вышло", 1, "")
        if name in self.deaf and not force:
            raise CliError("нет пути", EXIT_NO_PATH, "")
        self.switched.append(name)

    def probe_portal(self, name):
        self.probed.append(name)
        if name in self.deaf:
            raise CliError("нет пути", EXIT_NO_PATH, "")

    def repick_port(self):
        self.repicked += 1
        if isinstance(self.repick, Exception):
            raise self.repick
        return None if self.repick == "alive" else self.repick


def make(groxy=None, alive=True, policy=POLICY):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    f = Failover(db, groxy or FakeGroxy(), "wg1", policy)
    f.probe_public = staticmethod(lambda address, port=22: alive)
    f._standby = lambda ip: None
    f.tunnel_works = lambda since: True
    return f


print("== здоровый портал ==")
f = make()
check("ничего не делаем", None, f.evaluate(snapshot(NOW - 30), NOW))

print("== моргнувший handshake не рвёт соединения ==")
# Первая неудачная проверка только засекает время. Переключаться по ней значит
# рвать зарубежный трафик тридцати шести людям из-за одной потерянной секунды.
f = make()
check("первый раз молчим", None, f.evaluate(snapshot(NOW - 400), NOW))
check("и второй, пока не выдержано", None, f.evaluate(snapshot(NOW - 500), NOW + 100))
check("переключения не было", [], f._groxy.switched)

print("== портал не отвечает достаточно долго ==")
groxy = FakeGroxy()
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
message = f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)
check("переключились", ["sweden"], groxy.switched)
check("сообщено", True, message is not None and "sweden" in message)
# Сообщение короткое: откуда, куда, почему. Без объяснений про то, как
# устроен фейловер, — их читают один раз, а сообщение приходит в тревожный
# момент.
check("названа причина", True, "handshake" in message)
check("названы оба портала", True, "nether" in message and "sweden" in message)
check("без лишних абзацев", 1, len(message.strip().splitlines()))

print("== выздоровление до выдержки отменяет переключение ==")
groxy = FakeGroxy()
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
f.evaluate(snapshot(NOW - 10), NOW + 100)
f.evaluate(snapshot(NOW - 400), NOW + 200)
# Отсчёт пошёл заново, значит к NOW+200+выдержка ещё рано.
check("переключения не было", [], groxy.switched)

print("== второй раз подряд не мотаемся ==")
groxy = FakeGroxy()
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)
check("одно переключение", 1, len(groxy.switched))
later = NOW + POLICY.switch_after_seconds + 60
f.evaluate(snapshot(later - 400), later)
f.evaluate(snapshot(later - 600), later + POLICY.switch_after_seconds)
check("второго не случилось — держит пауза", 1, len(groxy.switched))

print("== переключаться некуда ==")
groxy = FakeGroxy(portals=[PortalInfo("nether", True, "198.51.100.10", 51901, "10.77.77.1")])
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
message = f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)
check("сообщено об этом", True, message is not None and "некуда" in message)
# Повторять это каждую минуту — значит превратить в фон.
again = f.evaluate(snapshot(NOW - 700), NOW + POLICY.switch_after_seconds + 60)
check("но только один раз", None, again)

print("== запасной портал тоже лежит ==")
groxy = FakeGroxy()
f = make(groxy, alive=False)
f.evaluate(snapshot(NOW - 400), NOW)
message = f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)
check("не переключились на мёртвый", [], groxy.switched)
check("названы запасные", True, message is not None and "sweden" in message)

print("== переключение сорвалось ==")
groxy = FakeGroxy(fail_switch=True)
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
message = f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)
check("сказано, что переключение не удалось", True, message is not None and "не удалось" in message)

print("== портала нет вовсе ==")
# Автопереключением это не лечится: непонятно, с чего переключать.
f = make()
check("молчим", None, f.evaluate(snapshot(NOW, name=None), NOW))

print("== прежний портал ожил ==")
groxy = FakeGroxy()
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)
after = NOW + POLICY.switch_after_seconds + 10
check("сразу после ухода не проверяем", None, f.evaluate(snapshot(after - 10, name="sweden"), after))
check("и туннелем не дёргаем", [], groxy.probed)
after = NOW + POLICY.switch_after_seconds + POLICY.return_probe_seconds
message = f.evaluate(snapshot(after - 10, name="sweden"), after)
check("предложено вернуться", True, message is not None and "снова отвечает" in message)
check("сказано, что активно сейчас", True, "sweden" in message)
check("одной строкой", 1, len(message.strip().splitlines()))
repeat = f.evaluate(snapshot(after - 5, name="sweden"), after + 60)
check("предложение не повторяется", None, repeat)

print("== ручное переключение ведёт себя как автоматическое ==")
# Иначе человек нажимает кнопку, а через пятнадцать минут получает тревогу о
# мёртвом боте от портала, с которого сам же ушёл.
groxy = FakeGroxy()
f = make(groxy)
warned = []
f._standby = lambda ip: warned.append(ip)
f.announce_manual_switch("sweden")
check("прежний портал предупреждён", ["10.77.77.1"], warned)
check("пауза от мотания взведена", True, f._int("last_switch_at") is not None)

print("== после ручного возврата не предлагают уйти обратно ==")
# Случилось на живом узле 07.09: вернули владельца на основной портал, а бот
# через минуту предложил вернуться на резервный, с которого только что ушли.
# «Откуда ушли» значит «откуда вынудили», и добровольный уход такого долга не
# создаёт.
groxy = FakeGroxy()
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)  # ушли на sweden
f.announce_manual_switch("nether")  # человек вернул обратно кнопкой
after = NOW + POLICY.switch_after_seconds + 30
check(
    "предложения вернуться нет",
    None,
    f.evaluate(snapshot(after - 10, name="nether"), after),
)

print("== ручное переключение на портал, до которого туннель не встал ==")
# 06.12: переход на nether «прошёл», а UDP до него не доходил. Клиенты и бот
# остались без связи, а пауза от мотания не давала автопереключению вернуть
# прежний портал полчаса.


class StatsGroxy(FakeGroxy):
    """CLI, у которого туннель работает только до перечисленных порталов."""

    def __init__(self, working, **kw):
        super().__init__(**kw)
        self.working = set(working)
        self.active = "sweden"

    def use_portal(self, name, force=False):
        super().use_portal(name, force)
        self.active = name

    def list_portals(self):
        return tuple(
            PortalInfo(p.name, p.name == self.active, p.endpoint, p.port, p.tunnel_portal_ip)
            for p in self.portals
        )

    def stats(self):
        import time as _t
        hs = int(_t.time()) if self.active in self.working else 0
        return snapshot(hs, name=self.active)


def make_manual(groxy):
    f = make(groxy, policy=FailoverPolicy(confirm_seconds=10))
    del f.tunnel_works  # здесь проверяется настоящая
    ticks = iter(range(0, 1000, 5))
    f._clock = lambda: next(ticks)
    f._sleep = lambda s: None
    # Reporter отвечает тогда же, когда есть handshake: подменяем только сеть.
    import groxy_bot.failover as fo
    fo.net.get_json = lambda *a, **kw: {"ok": True}
    return f


groxy = StatsGroxy(working={"sweden"})
f = make_manual(groxy)
message = f.switch_manually("nether")
check("ушли и вернулись", ["nether", "sweden"], groxy.switched)
check("сказано, что вернули", True, "вернул «sweden»" in message)
check("одной строкой", 1, len(message.strip().splitlines()))
check("пауза от мотания не держит", None, f._int("last_switch_at"))

print("== ручное переключение на рабочий портал ==")
groxy = StatsGroxy(working={"sweden", "nether"})
f = make_manual(groxy)
message = f.switch_manually("nether")
check("переключились один раз", ["nether"], groxy.switched)
check("сказано, что туннель проверен", True, "проверен" in message)
check("пауза взведена", True, f._int("last_switch_at") is not None)

print("== не работает ни новый, ни прежний ==")
groxy = StatsGroxy(working=set())
f = make_manual(groxy)
message = f.switch_manually("nether")
check("всё равно вернули прежний", ["nether", "sweden"], groxy.switched)
check("сказано, что и он молчит", True, "не отвечает" in message)

print("== reporter не отвечает при свежем handshake ==")
# Как 11.09: WireGuard договаривается, а данные не ходят.
import groxy_bot.failover as fo  # noqa: E402

groxy = StatsGroxy(working={"sweden", "nether"})
f = make_manual(groxy)


def reporter(address, port, path, device=None, timeout=None):
    if groxy.active == "nether":
        raise fo.net.TransportError("TimeoutError: timed out", device)
    return {"ok": True}


fo.net.get_json = reporter
message = f.switch_manually("nether")
check("вернули прежний", ["nether", "sweden"], groxy.switched)

print("== порт перестал проходить: чиним, а не уходим ==")
# 25.12: адрес nether резали на одном аплинке из двух. Клиенты девять минут
# сидели без зарубежного трафика, хотя с соседнего порта туннель работал.
groxy = FakeGroxy(repick=24123)
f = make(groxy)
message = f.evaluate(snapshot(NOW - 400), NOW)
check("порт подобран в первый же круг", 1, groxy.repicked)
check("назван портал и порт", True, "nether" in message and "24123" in message)
check("портал не меняли", [], groxy.switched)
check("отсчёт до переключения снят", None, f._int("unhealthy_since"))

print("== найденный порт тут же умер ==")
later = NOW + 300
check("второй раз не подбираем", None, f.evaluate(snapshot(later - 400), later))
check("подбор был один", 1, groxy.repicked)
f.evaluate(snapshot(later - 600), later + POLICY.switch_after_seconds)
check("ушли на запасной", ["sweden"], groxy.switched)
much_later = NOW + POLICY.repick_cooldown_seconds + 1
f.evaluate(snapshot(much_later - 400), much_later)
check("после паузы подбор снова разрешён", 2, groxy.repicked)

print("== уйти некуда: подбор повторяется, пока обрыв длится ==")
groxy = FakeGroxy(deaf={"sweden"})
f = make(groxy)
for minute in range(0, 20):
    f.evaluate(snapshot(NOW - 400), NOW + minute * 60)
check("попытки раз в пять минут", 4, groxy.repicked)
groxy.repick = 23456
messages = [f.evaluate(snapshot(NOW - 400), NOW + m * 60) for m in range(20, 26)]
check("порт появился — починились", 1, sum("23456" in (m or "") for m in messages))

print("== подбор на прежнем портале не лишает починки новый ==")
groxy = FakeGroxy()
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)
groxy.repick = 25000
t = NOW + 600
message = f.evaluate(snapshot(t - 200, name="sweden"), t)
check("sweden починен сразу", True, message is not None and "sweden" in message)

print("== занятая блокировка попыткой не считается ==")
groxy = FakeGroxy(repick=CliError("занято", EXIT_BUSY, ""))
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
f.evaluate(snapshot(NOW - 460), NOW + 60)
check("пробуем в следующий же круг", 2, groxy.repicked)

print("== подбор дал handshake, но не данные ==")
# Свежий handshake отменял бы уход с туннеля, по которому ничего не идёт.
groxy = FakeGroxy()
f = make(groxy)
f.tunnel_works = lambda since: False
f.evaluate(snapshot(NOW - 400), NOW)
f.evaluate(snapshot(NOW + 50), NOW + 60)
f.evaluate(snapshot(NOW + 170), NOW + POLICY.switch_after_seconds)
check("всё равно ушли", ["sweden"], groxy.switched)
groxy = FakeGroxy()
f = make(groxy)
f.tunnel_works = lambda since: True
f.evaluate(snapshot(NOW - 400), NOW)
f.evaluate(snapshot(NOW + 50), NOW + 60)
check("данные пошли — отсчёт снят", None, f._int("unhealthy_since"))
check("и доверие вернулось", None, f._get("data_doubted"))

print("== reporter молчит, а туннель работает: не уходим ==")
groxy = FakeGroxy()
f = make(groxy)
f.tunnel_works = lambda since: False
f.evaluate(snapshot(NOW - 400), NOW)
groxy.repick = "alive"
got = [f.evaluate(snapshot(NOW + m * 60 - 10), NOW + m * 60) for m in range(1, 30)]
check("не переключились", [], groxy.switched)
check("ложных тревог нет", [None] * 29, got)
check("сомнение снято", None, f._get("data_doubted"))

print("== ручное переключение снимает старые сомнения ==")
groxy = FakeGroxy()
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
check("сомнение было", "nether", f._get("data_doubted"))
f.announce_manual_switch("sweden")
check("и снято", None, f._get("data_doubted"))

print("== подбор не помог: дальше как раньше ==")
groxy = FakeGroxy()
f = make(groxy)
check("промежуточного сообщения нет", None, f.evaluate(snapshot(NOW - 400), NOW))
f.evaluate(snapshot(NOW - 500), NOW + 60)
check("подбор один на обрыв", 1, groxy.repicked)
f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)
check("переключились в срок", ["sweden"], groxy.switched)

print("== туннель оказался жив ==")
groxy = FakeGroxy(repick="alive")
f = make(groxy)
check("молчим", None, f.evaluate(snapshot(NOW - 400), NOW))
check("отсчёт снят: данные идут", None, f._int("unhealthy_since"))

print("== старый sudoers: подбор запрещён, переключение работает ==")
groxy = FakeGroxy(repick=CliError("sudo отказал", 1, ""))
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)
check("переключились", ["sweden"], groxy.switched)

print("== запасной жив, но туннель до него не проходит ==")
groxy = FakeGroxy(deaf={"sweden"})
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
t = NOW + POLICY.switch_after_seconds
message = f.evaluate(snapshot(NOW - 600), t)
check("не переключились", [], groxy.switched)
check("сказано почему", True, message is not None and "туннель не проходит" in message)
check("повторно не сообщаем", None, f.evaluate(snapshot(NOW - 700), t + 60))
f.evaluate(snapshot(t + 100), t + 110)
f.evaluate(snapshot(t - 300), t + 200)
again = f.evaluate(snapshot(t - 300), t + 200 + POLICY.switch_after_seconds)
check("о следующем обрыве сообщаем снова", True, "туннель не проходит" in (again or ""))
flaps = []
for i in range(1, 13):
    f.probe_public = staticmethod(lambda address, port=22, up=i % 4 == 0: up)
    flaps.append(f.evaluate(snapshot(t - 300), t + 400 + i * 60))
check("мигающая TCP-проба не плодит тревоги", 1, sum(m is not None for m in flaps))
f.probe_public = staticmethod(lambda address, port=22: True)
groxy.deaf.clear()
f.evaluate(snapshot(t - 300), t + 1200)
check("ожил — ушли сразу, пауза не мешает", ["sweden"], groxy.switched)

print("== из двух запасных берём тот, до которого есть туннель ==")
groxy = FakeGroxy(
    portals=[
        PortalInfo("nether", True, "192.0.2.6", 51901, "10.77.77.1"),
        PortalInfo("norway", False, "192.0.2.7", 51902, "10.77.77.1"),
        PortalInfo("sweden", False, "192.0.2.8", 51902, "10.77.77.1"),
    ],
    deaf={"norway"},
)
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)
check("взяли второй", ["sweden"], groxy.switched)

print("== кнопка на глухой портал: клиентов не трогаем ==")
groxy = StatsGroxy(working={"sweden"}, deaf={"nether"})
f = make_manual(groxy)
f._set("switched_from", "nether")
f._set("last_switch_at", 12345)
message = f.switch_manually("nether")
check("переключений не было вовсе", [], groxy.switched)
check("сказано, где остались", True, "Остался на «sweden»" in message)
check("одной строкой", 1, len(message.strip().splitlines()))
check("пауза прежняя", 12345, f._int("last_switch_at"))
check("помним, откуда ушли", "nether", f._get("switched_from"))

print("== «снова отвечает» только после проверки туннеля ==")
# 03.12, 15.12 и 25.12 сообщение приходило по одной удачной TCP-пробе.
groxy = FakeGroxy()
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)
groxy.deaf.add("nether")
t = NOW + POLICY.switch_after_seconds + POLICY.return_probe_seconds
check("TCP есть, туннеля нет — молчим", None, f.evaluate(snapshot(t - 10, name="sweden"), t))
f.evaluate(snapshot(t + 50, name="sweden"), t + 60)
check("проверяем не каждый круг", 1, len(groxy.probed))
groxy.deaf.clear()
t += POLICY.return_probe_seconds
message = f.evaluate(snapshot(t - 10, name="sweden"), t)
check("туннель есть — сообщили", True, message is not None and "(туннель проверен)" in message)

print("== проверка туннеля сломана: сообщаем с оговоркой ==")
groxy = FakeGroxy()
f = make(groxy)
f.evaluate(snapshot(NOW - 400), NOW)
f.evaluate(snapshot(NOW - 600), NOW + POLICY.switch_after_seconds)


def broken(name):
    raise CliError("sudo отказал", 1, "")


groxy.probe_portal = broken
t = NOW + POLICY.switch_after_seconds + POLICY.return_probe_seconds
message = f.evaluate(snapshot(t - 10, name="sweden"), t)
check("не промолчали", True, message is not None and "туннель не проверен" in message)

print("== бот новее CLI: возврат работает и без --force ==")


class OldCli(StatsGroxy):
    def use_portal(self, name, force=False):
        if force:
            raise CliError("unknown flag '--force'", 1, "")
        super().use_portal(name)


groxy = OldCli(working={"sweden"})
f = make_manual(groxy)
message = f.switch_manually("nether")
check("вернулись на sweden", ["nether", "sweden"], groxy.switched)

print()
print(f"прошло: {passed}, упало: {failed}")
sys.exit(1 if failed else 0)
