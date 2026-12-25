"""Автопереключение портала.

Логика живёт здесь, а действие — в CLI: переключает `groxy bridge use-portal`,
который берёт общую блокировку, перерендеривает `wg1.conf` и перезапускает
интерфейс. Бот только решает, когда его позвать.

Четыре решения определяют устройство.

**Сначала чинится порт, потом меняется портал.** Адрес портала могут резать на
одном из аплинков бриджа, а аплинк зависит от порта отправителя: 25.12 с
четверти портов nether работал полностью. Смена порта не перезапускает `wg1` и
оставляет клиентов на их портале, поэтому она пробуется первой. Не помогла —
отсчёт до переключения идёт как раньше, а подбор повторяется, пока обрыв
длится: уйти может быть некуда или рано, и тогда это единственный выход.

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
    # Когда подбирать порт снова. После удачного подбора пауза длинная: если
    # найденный порт тут же умер, дело не в нём, и пора уходить на другой
    # портал. После неудачного — короткая: порт мог появиться.
    repick_cooldown_seconds: int = 900
    repick_retry_seconds: int = 300
    # Как часто проверять туннелем портал, с которого пришлось уйти. Проверка
    # мёртвого занимает до полуминуты, и всё это время бот не отвечает.
    return_probe_seconds: int = 900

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
        self._clear("data_doubted")
        self._clear("switched_from")
        self._clear("return_offered")

    def _snapshot_state(self) -> dict[str, str]:
        rows = self._db.execute("SELECT key, value FROM failover").fetchall()
        return {row["key"]: row["value"] for row in rows}

    def _restore_state(self, state: dict[str, str]) -> None:
        self._db.execute("DELETE FROM failover")
        for key, value in state.items():
            self._set(key, value)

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

        before = self._snapshot_state()
        self.announce_manual_switch(target)
        started = int(time.time()) - 5
        try:
            self._groxy.use_portal(target)
        except cli.CliError as exc:
            if exc.no_path:
                # Переключения не было, значит и следов от него быть не
                # должно: ни паузы от мотания, ни забытого «откуда ушли».
                self._restore_state(before)
                log.warning("до %s туннель не проходит, остаёмся", target)
                stay = f" Остался на «{previous}», связь не прерывалась." if previous else ""
                return f"⚠️ «{target}» не отвечает ни с одного порта.{stay}"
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
            # force: мы уже на неработающем портале, отказ оставил бы на нём.
            try:
                self._groxy.use_portal(previous, force=True)
            except cli.CliError as exc:
                if exc.returncode != 1:
                    raise
                # CLI старее бота флага не знает и проверки не делает.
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
        doubted = False
        if healthy and self._get("data_doubted") == snapshot.portal.name:
            # Подбор порта мог добыть handshake без данных. Верить возрасту
            # handshake после этого нельзя: он обновлялся бы вечно, отменяя
            # уход с мёртвого туннеля. Но и reporter один не судья — его может
            # не быть вовсе, — поэтому его молчание перепроверяет repick-port:
            # тот сначала пингует портал через сам туннель.
            doubted = not self.tunnel_works(0)
            healthy = not doubted
            if healthy:
                self._clear("data_doubted")

        if healthy:
            if self._int("unhealthy_since") is not None:
                log.info("портал %s снова здоров", snapshot.portal.name)
                self._recovered()
            return self._maybe_offer_return(snapshot, now)

        since = self._int("unhealthy_since")
        if since is None:
            self._set("unhealthy_since", now)
            log.info(
                "портал %s нездоров (handshake %s) — засекаю",
                snapshot.portal.name,
                "никогда" if age is None else f"{age} с",
            )
        works, message = self._try_repick(snapshot.portal.name, now, force=doubted)
        if works or since is None:
            return message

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

    def _recovered(self) -> None:
        """Обрыв кончился: о следующем надо сообщать заново."""
        for key in (
            "unhealthy_since",
            "data_doubted",
            "no_candidate_reported",
            "no_alive_reported",
            "no_tunnel_reported",
        ):
            self._clear(key)

    def _try_repick(
        self, name: str, now: int, force: bool = False
    ) -> tuple[bool, str | None]:
        """Подобрать другой порт до того же портала.

        Возвращает, работает ли туннель, и текст для владельца, если его
        пришлось чинить. `force` не ждёт срока следующей попытки.

        Срок следующей попытки у каждого портала свой: подбор, потраченный на
        прежний портал, не должен оставлять без починки новый.

        Неудача не сообщается: отсчёт до переключения уже идёт, и человек
        получит одно сообщение с итогом, а не два с промежуточными.
        """
        key = f"repick_after:{name}"
        after = self._int(key)
        if after is not None and now < after and not force:
            return False, None
        try:
            port = self._groxy.repick_port()
        except cli.CliError as exc:
            log.warning("подбор порта до %s не помог: %s", name, exc)
            if exc.busy:
                return False, None  # не попытка: не дождались блокировки
            wait = self._policy.repick_cooldown_seconds
            if exc.no_path:
                wait = self._policy.repick_retry_seconds
                self._set("data_doubted", name)
            self._set(key, now + wait)
            return False, None
        if port is None:
            log.info("туннель до %s отвечает, порт не трогаю", name)
            self._recovered()
            return True, None
        self._set(key, now + self._policy.repick_cooldown_seconds)
        self._recovered()
        log.warning("туннель до %s восстановлен на порту %d", name, port)
        return True, f"🔧 Туннель до {name} пропал, восстановил на другом порту ({port})."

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

        # Предупреждаем прежний портал до переключения, пока туннель до него
        # ещё может работать.
        if snapshot.portal and snapshot.portal.tunnel_address:
            self._standby(snapshot.portal.tunnel_address)

        target = None
        for candidate in alive:
            log.warning("переключаюсь с %s на %s", current, candidate.name)
            try:
                self._groxy.use_portal(candidate.name)
            except cli.CliError as exc:
                if exc.no_path:
                    log.warning("до %s туннель не проходит", candidate.name)
                    continue
                log.error("переключение не удалось: %s", exc)
                return (
                    f"🚨 {current} не отвечает, переключение на {candidate.name} "
                    f"не удалось: {exc}"
                )
            target = candidate
            break
        if target is None:
            # Узлы живы, а туннели до них нет. Паузу от мотания не взводим:
            # переключения не было, и следующий круг обязан попробовать снова.
            if self._get("no_tunnel_reported") != current:
                self._set("no_tunnel_reported", current)
                names = ", ".join(p.name for p in alive)
                return f"🚨 {current} не отвечает, до запасных туннель не проходит: {names}."
            return None

        self._set("last_switch_at", now)
        self._set("switched_from", current)
        # Только что убедились, что он молчит; первая проверка — позже.
        self._set("return_probed_at", now)
        self._recovered()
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

        # Проба выше — одно TCP-соединение, и сама по себе она врёт: 03.12 и
        # 15.12 «снова отвечает» приходило о портале, до которого туннель не
        # вставал. Поэтому перед сообщением проверяется сам туннель.
        last = self._int("return_probed_at")
        if last is not None and now - last < self._policy.return_probe_seconds:
            return None
        self._set("return_probed_at", now)
        try:
            self._groxy.probe_portal(previous)
        except cli.CliError as exc:
            log.info("%s отвечает по TCP, туннель: %s", previous, exc)
            if exc.busy:
                self._clear("return_probed_at")
            if exc.busy or exc.no_path:
                return None
            # Сломалась сама проверка (например, старое правило sudoers).
            # Лучше сообщить с оговоркой, чем промолчать навсегда.
            checked = "узел, туннель не проверен"
        else:
            checked = "туннель проверен"

        self._set("return_offered", previous)
        active = snapshot.portal.name if snapshot.portal else "?"
        return f"ℹ️ {previous} снова отвечает ({checked}). Активен {active}."

