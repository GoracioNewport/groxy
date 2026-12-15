"""Автопереключение портала.

Логика живёт здесь, а действие — в CLI: переключает `groxy bridge use-portal`,
который берёт общую блокировку, перерендеривает `wg1.conf` и перезапускает
интерфейс. Бот только решает, когда его позвать.

Три решения определяют устройство.

**Переключение стоит всем клиентам нескольких секунд зарубежного трафика.**
Поэтому оно не происходит по одной неудачной проверке: портал должен быть
нездоров непрерывно заданное время. Моргнувший handshake — не повод рвать
соединения тридцати шести людям.

**Обратно автоматически не возвращаемся.** Переключение туда вынужденное,
возврат — нет, и второй обрыв человек должен получить в удобное ему время, а
не ночью. Бот сообщает, что основной портал ожил, и даёт кнопку.

**Живость проверяется двумя независимыми путями.** Возраст handshake говорит о
туннеле, проба на публичный адрес — об узле. Без второй пробы падение туннеля
неотличимо от падения узла, и бот мог бы переключиться на портал, который сам
лежит.
"""

from __future__ import annotations

import logging
import os
import socket
import sqlite3
import time
from dataclasses import dataclass

from . import cli, net

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS failover (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Порт для пробы, независимой от туннеля. sshd — единственная служба, которая
# на порталах есть всегда и отвечает на TCP. Это признак «узел жив», а не
# «туннель заработает»: последнее без переключения не проверить никак.
PROBE_PORT = 22
PROBE_TIMEOUT = 5.0

# Порт reporter'а на портале. Значение продублировано из модуля portal
# намеренно: импорт оттуда завёл бы круг, а число одно и меняется вместе.
PORTAL_REPORTER_PORT = 9101


@dataclass(frozen=True)
class FailoverPolicy:
    # Handshake старше этого — портал считается нездоровым. WireGuard с
    # keepalive обновляет его каждые 25 секунд.
    unhealthy_after_seconds: int = 180
    # Сколько держаться нездоровым, прежде чем переключаться.
    switch_after_seconds: int = 180
    # Не переключаться повторно раньше этого срока. Защита от мотания
    # туда-сюда, когда лежит не портал, а что-то общее.
    cooldown_seconds: int = 1800
    # Сколько ручное переключение ждёт, что туннель до нового портала
    # заработал, прежде чем вернуть прежний. WireGuard с keepalive сходится за
    # секунды; запас — на медленный первый ответ reporter'а.
    confirm_seconds: int = 45

    @classmethod
    def from_env(cls) -> "FailoverPolicy":
        """Пороги из окружения юнита.

        Нужны настраиваемыми ради боевой проверки: со значениями по умолчанию
        первый обрыв растянулся бы на шесть минут ожидания, и объявленное окно
        пришлось бы держать открытым всё это время. Править ради проверки код
        на боевом узле — худший из вариантов.
        """

        def num(name: str, default: int) -> int:
            raw = os.environ.get(name)
            if raw is None:
                return default
            try:
                return int(raw)
            except ValueError:
                return default

        return cls(
            unhealthy_after_seconds=num("GROXY_FAILOVER_UNHEALTHY", 180),
            switch_after_seconds=num("GROXY_FAILOVER_AFTER", 180),
            cooldown_seconds=num("GROXY_FAILOVER_COOLDOWN", 1800),
            confirm_seconds=num("GROXY_FAILOVER_CONFIRM", 45),
        )


class Failover:
    def __init__(
        self,
        db: sqlite3.Connection,
        groxy: cli.Groxy,
        device: str,
        policy: FailoverPolicy | None = None,
    ) -> None:
        self._db = db
        self._db.executescript(SCHEMA)
        self._groxy = groxy
        self._device = device
        self._policy = policy or FailoverPolicy.from_env()
        # Подменяются в тестах: ожидание туннеля не должно занимать там
        # настоящие сорок пять секунд.
        self._sleep = time.sleep
        self._clock = time.monotonic

    # -- состояние ----------------------------------------------------------

    def _get(self, key: str) -> str | None:
        row = self._db.execute(
            "SELECT value FROM failover WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def _set(self, key: str, value: str) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO failover (key, value) VALUES (?, ?)",
            (key, str(value)),
        )

    def _clear(self, key: str) -> None:
        self._db.execute("DELETE FROM failover WHERE key = ?", (key,))

    def _int(self, key: str) -> int | None:
        raw = self._get(key)
        if raw is None:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    # -- пробы --------------------------------------------------------------

    @staticmethod
    def probe_public(address: str, port: int = PROBE_PORT) -> bool:
        """Отвечает ли узел на публичном адресе, мимо туннеля.

        Соединение сразу закрывается: нам нужен только факт, что оно
        установилось. Отказ в соединении и таймаут одинаково означают
        «недоступен» — различать их незачем, действие одно.
        """
        try:
            with socket.create_connection((address, port), timeout=PROBE_TIMEOUT):
                return True
        except OSError:
            return False

    def _standby(self, tunnel_ip: str) -> None:
        """Просит портал больше не ждать пингов.

        Без этого watchdog прежнего активного портала через пятнадцать минут
        пришлёт «бот не отвечает» — пинги-то к нему больше не ходят. Попытка
        не обязана удаться: если портал лёг, сказать ему всё равно нечего, а
        текст тревоги про переключение предупреждает.
        """
        try:
            net.get_json(
                tunnel_ip, PORTAL_REPORTER_PORT, "/standby", device=self._device,
                timeout=PROBE_TIMEOUT,
            )
            log.info("портал %s переведён в режим ожидания", tunnel_ip)
        except net.TransportError as exc:
            log.info("не удалось предупредить портал %s: %s", tunnel_ip, exc)

    def announce_manual_switch(self, target: str) -> None:
        """Готовит состояние к переключению, сделанному человеком.

        Ручное переключение обязано вести себя как автоматическое во всём, что
        касается последствий: прежний портал надо предупредить, чтобы его
        watchdog не счёл бота умершим, и отсчёт «нездоров» сбросить. Иначе
        человек нажимает кнопку, а через пятнадцать минут получает тревогу о
        мёртвом боте от портала, с которого сам же ушёл.

        А вот «откуда ушли» здесь наоборот **стирается**. Это поле значит
        «портал, с которого нас вынудили уйти», и живёт ровно затем, чтобы
        сообщить, когда он оживёт. Добровольный уход такого долга не создаёт:
        записав его, бот предлагал вернуться на портал, с которого человек
        только что осознанно ушёл. Ровно это и случилось 07.09 сразу после
        возврата на основной портал.
        """
        try:
            portals = self._groxy.list_portals()
        except cli.CliError as exc:
            log.info("не удалось прочитать порталы перед ручным переключением: %s", exc)
            portals = ()
        current = next((p for p in portals if p.active), None)
        if current and current.tunnel_portal_ip and current.name != target:
            self._standby(current.tunnel_portal_ip)
        self._set("last_switch_at", int(time.time()))
        self._clear("unhealthy_since")
        self._clear("switched_from")
        self._clear("return_offered")

    def tunnel_works(self, since: int) -> bool:
        """Ходят ли данные до активного портала прямо сейчас.

        Нужны оба признака. Handshake, полученный после переключения, говорит,
        что WireGuard договорился; ответ reporter'а через туннель — что по нему
        идут данные. Одного handshake мало: 11.09 он оставался свежим, пока
        данные терялись.
        """
        try:
            snapshot = self._groxy.stats()
        except cli.CliError as exc:
            log.info("не удалось прочитать состояние туннеля: %s", exc)
            return False
        link = snapshot.portal
        if link is None or not link.latest_handshake or link.latest_handshake < since:
            return False
        if not link.tunnel_address:
            return True
        try:
            net.get_json(
                link.tunnel_address, PORTAL_REPORTER_PORT, "/ping",
                device=self._device, timeout=PROBE_TIMEOUT,
            )
            return True
        except net.TransportError:
            return False

    def _wait_tunnel(self, since: int) -> bool:
        deadline = self._clock() + self._policy.confirm_seconds
        while True:
            if self.tunnel_works(since):
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(5)

    def switch_manually(self, target: str) -> str:
        """Переключение по кнопке: с проверкой и возвратом. Возвращает текст
        для владельца.

        06.12 переход на nether прошёл «успешно», а туннель так и не поднялся:
        до портала не доходил UDP. Сорок клиентов остались без зарубежного
        трафика, а бот — без связи с Telegram, потому что ходит туда через тот
        же туннель. Вернуть кнопкой было нельзя, автопереключение держала
        пауза от мотания. Поэтому проверка — здесь, сразу, а не в следующем
        круге фоновой проверки, и возврат не ждёт человека.
        """
        try:
            portals = self._groxy.list_portals()
        except cli.CliError:
            portals = ()
        previous = next((p.name for p in portals if p.active), None)

        self.announce_manual_switch(target)
        started = int(time.time()) - 5
        try:
            self._groxy.use_portal(target)
        except cli.CliError as exc:
            log.error("ручное переключение не удалось: %s", exc)
            return f"🚨 Переключиться на «{target}» не удалось: {exc}"

        wait = self._policy.confirm_seconds
        if self._wait_tunnel(started):
            return f"Активный портал теперь «{target}». Туннель проверен."

        if not previous or previous == target:
            return (
                f"⚠️ Туннель до «{target}» не заработал за {wait} с, "
                f"а вернуться некуда."
            )

        log.warning("туннель до %s не заработал, возвращаю %s", target, previous)
        try:
            self._groxy.use_portal(previous)
        except cli.CliError as exc:
            log.error("возврат не удался: %s", exc)
            return (
                f"🚨 Туннель до «{target}» не заработал за {wait} с, "
                f"и вернуть «{previous}» не удалось: {exc}"
            )
        # Неудачная попытка не должна взводить паузу от мотания: если и
        # прежний портал не поднимется, автопереключение обязано сработать
        # сразу, а не через полчаса.
        self._clear("last_switch_at")
        back = self._wait_tunnel(int(time.time()) - 5)
        tail = "" if back else " Но и он пока не отвечает, слежу."
        return (
            f"⚠️ Туннель до «{target}» не заработал за {wait} с, "
            f"вернул «{previous}».{tail}"
        )

    # -- решение ------------------------------------------------------------

    def evaluate(self, snapshot: cli.Snapshot, now: int) -> str | None:
        """Один круг. Возвращает текст для отправки владельцу, если есть что.

        Ничего не отправляет сама: доставка умеет отказывать и выбирать путь,
        и смешивать её с решением значило бы, что неудачная отправка меняет
        состояние переключения.
        """
        policy = self._policy

        if snapshot.portal is None:
            # Портал не выбран вовсе — это чинится руками, автопереключением
            # такое не лечится: непонятно, с чего переключать.
            return None

        age = now - snapshot.portal.latest_handshake if snapshot.portal.latest_handshake else None
        healthy = age is not None and age <= policy.unhealthy_after_seconds

        if healthy:
            if self._int("unhealthy_since") is not None:
                log.info("портал %s снова здоров", snapshot.portal.name)
                self._clear("unhealthy_since")
            return self._maybe_offer_return(snapshot, now)

        since = self._int("unhealthy_since")
        if since is None:
            self._set("unhealthy_since", now)
            log.info(
                "портал %s нездоров (handshake %s) — засекаю",
                snapshot.portal.name,
                "никогда" if age is None else f"{age} с",
            )
            return None

        if now - since < policy.switch_after_seconds:
            return None

        last_switch = self._int("last_switch_at")
        if last_switch is not None and now - last_switch < policy.cooldown_seconds:
            log.info(
                "переключение отложено: прошлое было %d мин назад",
                (now - last_switch) // 60,
            )
            return None

        return self._switch_away(snapshot, now, age)

    def _switch_away(
        self, snapshot: cli.Snapshot, now: int, age: int | None
    ) -> str | None:
        current = snapshot.portal.name if snapshot.portal else ""
        try:
            portals = self._groxy.list_portals()
        except cli.CliError as exc:
            log.error("не удалось прочитать список порталов: %s", exc)
            return None

        candidates = [p for p in portals if p.name != current and p.endpoint]
        if not candidates:
            # Сообщаем один раз: без запасного портала переключаться некуда, и
            # повторять это каждую минуту значит превратить в фон.
            if self._get("no_candidate_reported") != current:
                self._set("no_candidate_reported", current)
                return (
                    f"🚨 {current} не отвечает. Переключиться некуда: "
                    f"второго портала нет."
                )
            return None
        self._clear("no_candidate_reported")

        alive = [p for p in candidates if self.probe_public(p.endpoint)]
        if not alive:
            if self._get("no_alive_reported") != current:
                self._set("no_alive_reported", current)
                names = ", ".join(p.name for p in candidates)
                return f"🚨 {current} не отвечает, запасные тоже: {names}."
            return None
        self._clear("no_alive_reported")

        target = alive[0]
        # Предупреждаем прежний портал до переключения, пока туннель до него
        # ещё может работать.
        if snapshot.portal and snapshot.portal.tunnel_address:
            self._standby(snapshot.portal.tunnel_address)

        log.warning("переключаюсь с %s на %s", current, target.name)
        try:
            self._groxy.use_portal(target.name)
        except cli.CliError as exc:
            log.error("переключение не удалось: %s", exc)
            return (
                f"🚨 {current} не отвечает, переключение на {target.name} "
                f"не удалось: {exc}"
            )

        self._set("last_switch_at", now)
        self._set("switched_from", current)
        self._clear("unhealthy_since")
        self._clear("return_offered")

        detail = "handshake не было" if age is None else f"handshake {age // 60} мин"
        return f"⚠️ Портал: {current} → {target.name}. Причина: {detail}."

    def _maybe_offer_return(self, snapshot: cli.Snapshot, now: int) -> str | None:
        """Сообщает, что прежний портал ожил, — один раз.

        Возврат не делается сам: он стоит клиентам такого же обрыва, как уход,
        и вынужденным не является.
        """
        previous = self._get("switched_from")
        if not previous or self._get("return_offered") == previous:
            return None

        try:
            portals = self._groxy.list_portals()
        except cli.CliError:
            return None
        match = next((p for p in portals if p.name == previous), None)
        if match is None or not match.endpoint:
            return None
        if not self.probe_public(match.endpoint):
            return None

        self._set("return_offered", previous)
        active = snapshot.portal.name if snapshot.portal else "?"
        # Проба — TCP до узла, туннель она не проверяет: 03.12 nether «ожил»
        # так, хотя UDP до него не доходил. Возврат кнопкой это переживёт —
        # switch_manually проверит туннель и при неудаче вернёт как было.
        return f"ℹ️ {previous} снова отвечает (узел, туннель не проверен). Активен {active}."

