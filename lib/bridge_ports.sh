#!/usr/bin/env bash
# Подбор исходящего порта туннеля до портала. Sourced by the dispatcher; do
# not execute directly.
#
# Зачем. 25.12.2026 адрес nether стали резать на одном из двух аплинков
# бриджа. Аплинк выбирается хешем потока, то есть зависит от порта
# отправителя: с 10 портов из 40 доходило всё, с остальных 30 — ничего, и
# расклад часами не менялся. WireGuard же берёт порт один раз при старте и
# держит его, пока жив интерфейс, — неудачный порт означает мёртвый туннель
# при живом портале.
#
# Как. Порт проверяется не на wg1, а на отдельном интерфейсе с теми же
# ключами: без адреса и маршрутов, трафика клиентов он не касается. Доказательство
# одно — состоявшийся handshake: он требует пакета туда и обратно по тому же
# потоку, по которому потом пойдёт wg1.
#
# Найденный порт живёт в portals/<name>/listen-port.

readonly GROXY_EXIT_NO_PATH=12   # ни с одного порта портал не ответил

# Диапазон ниже ip_local_port_range (32768+), чтобы не спорить за порт с
# обычными исходящими сокетами. Полной гарантии это не даёт: Xray через tproxy
# занимает порты, куда ходят клиенты, а они любые. Поэтому занятый порт —
# штатный случай, его просто пропускаем.
readonly GROXY_PORT_MIN=20000
readonly GROXY_PORT_MAX=32767

readonly GROXY_SCOUT_IFACE='wgscout'

# Сколько портов пробовать и сколько всего на это тратить. При доле рабочих в
# четверть двадцать промахов подряд — 0,3 %.
GROXY_SCOUT_TRIES="${GROXY_SCOUT_TRIES:-20}"
GROXY_SCOUT_SECONDS="${GROXY_SCOUT_SECONDS:-25}"
# Сколько ждать, что wg1 заработает на новом порту. WireGuard повторяет
# инициацию раз в пять секунд, так что меньше десяти ставить нельзя.
GROXY_REPICK_CONFIRM="${GROXY_REPICK_CONFIRM:-15}"

_port_valid() {
    [[ "$1" =~ ^[1-9][0-9]{0,4}$ ]] && (( $1 >= 1024 && $1 <= 65535 ))
}

# Сохранённый порт портала либо ничего. Мусор в файле равен его отсутствию:
# порт — подсказка, а не условие работы туннеля.
_portal_saved_port() {
    local file="${GROXY_DIR}/bridge/portals/$1/listen-port" port=''
    [[ -f "${file}" ]] || return 0
    read -r port < "${file}" || true
    if _port_valid "${port}"; then printf '%s\n' "${port}"; fi
}

_portal_save_port() {
    write_atomic "${GROXY_DIR}/bridge/portals/$1/listen-port" 644 <<<"$2"
}

# Кандидаты по одному в строке: сначала сохранённый, дальше случайные без
# повторов. $2 — порт, который пробовать незачем.
_scout_candidates() {
    local saved="$1" skip="$2" port count=0
    local -A seen=()
    [[ -n "${skip}" ]] && seen["${skip}"]=1
    if [[ -n "${saved}" && -z "${seen[${saved}]:-}" ]]; then
        printf '%s\n' "${saved}"
        seen["${saved}"]=1
        count=1
    fi
    while (( count < GROXY_SCOUT_TRIES )); do
        port=$(( GROXY_PORT_MIN + SRANDOM % (GROXY_PORT_MAX - GROXY_PORT_MIN + 1) ))
        [[ -z "${seen[${port}]:-}" ]] || continue
        seen["${port}"]=1
        printf '%s\n' "${port}"
        count=$((count + 1))
    done
}

# Найти порт, с которого портал отвечает, и напечатать его.
#
#   0 — порт найден и напечатан;
#   1 — проверка состоялась, ни один порт не прошёл;
#   2 — проверить не удалось (не создался интерфейс, все порты заняты…).
#
# Разница между 1 и 2 существенна: первое — повод не переключаться, второе —
# поломка самой проверки, и она не должна мешать аварийному переключению.
#
# Вызывать под блокировкой состояния: имя интерфейса одно на всех.
#
# Тело — подоболочка ради своего trap: брошенный интерфейс с теми же ключами
# продолжал бы слать keepalive и перехватывать у wg1 сессию на портале.
_scout_port() (
    local name="$1" skip="${2:-}"
    local cfg_dir="${GROXY_DIR}/bridge" ifc="${GROXY_SCOUT_IFACE}"
    local PORTAL_NAME='' PORTAL_ENDPOINT='' PORTAL_PORT='' PORTAL_PUBKEY=''
    local PSK='' TUNNEL_SUBNET='' TUNNEL_PORTAL_IP='' TUNNEL_BRIDGE_IP=''
    # shellcheck source=/dev/null
    source "${cfg_dir}/portals/${name}/portal.env" || return 2
    : "${PORTAL_NAME}${TUNNEL_SUBNET}${TUNNEL_PORTAL_IP}${TUNNEL_BRIDGE_IP}"

    # Остаток от прерванного запуска. Блокировка у нас, значит он ничей.
    ip link del "${ifc}" 2>/dev/null || true
    # shellcheck disable=SC2064  # имя подставляется сейчас, и это намеренно
    trap "ip link del '${ifc}' 2>/dev/null || true" EXIT
    if ! ip link add "${ifc}" type wireguard; then
        log "warning: cannot create ${ifc} — port check skipped"
        return 2
    fi
    if ! wg set "${ifc}" private-key "${cfg_dir}/private.key" \
        || ! ip link set "${ifc}" up; then
        log "warning: cannot configure ${ifc} — port check skipped"
        return 2
    fi

    local port hs i tried=0 found='' deadline=$(( SECONDS + GROXY_SCOUT_SECONDS ))
    while read -r port; do
        (( SECONDS < deadline )) || break
        # Пир снимается и ставится заново ради таймеров: на одном и том же
        # WireGuard шлёт инициацию не чаще раза в пять секунд, а новый
        # отправляет её сразу, как только включён keepalive.
        wg set "${ifc}" peer "${PORTAL_PUBKEY}" remove 2>/dev/null || true
        # Порт занят — это не ответ портала, идём дальше и попыткой не считаем.
        wg set "${ifc}" listen-port "${port}" 2>/dev/null || continue
        if ! wg set "${ifc}" peer "${PORTAL_PUBKEY}" \
                preshared-key <(printf '%s\n' "${PSK}") \
                endpoint "${PORTAL_ENDPOINT}:${PORTAL_PORT}" \
                persistent-keepalive 25; then
            break
        fi
        tried=$((tried + 1))
        for (( i = 0; i < 10; i++ )); do
            sleep 0.1
            hs=$(wg show "${ifc}" latest-handshakes 2>/dev/null | cut -f2) || hs=''
            if [[ "${hs}" =~ ^[1-9][0-9]*$ ]]; then
                found="${port}"
                break 2
            fi
        done
    done < <(_scout_candidates "$(_portal_saved_port "${name}")" "${skip}")

    if [[ -n "${found}" ]]; then
        log "portal '${name}': handshake from port ${found} (tried ${tried})"
        printf '%s\n' "${found}"
        return 0
    fi
    (( tried > 0 )) || { log "warning: port check for '${name}' could not run"; return 2; }
    log "portal '${name}': no handshake from any of ${tried} ports"
    return 1
)

# Отвечает ли портал через wg1 прямо сейчас. Одного ответа из пяти хватает:
# вопрос «жив ли поток», а не «хорош ли он».
_wg1_alive() {
    ping -n -q -c "${2:-5}" -i 0.3 -W 1 -I wg1 "$1" >/dev/null 2>&1
}

# Пересадить живой wg1 на порт $2 и сразу заново договориться с порталом.
#
# Пир снимается и ставится заново намеренно. Проверка порта заняла сессию на
# портале, и пока у wg1 цел прежний ключ, он продолжал бы шифровать им в
# пустоту: WireGuard замечает это только через пятнадцать секунд. Новый пир
# начинает с handshake.
#
# Одной командой: ядро сначала меняет порт, и если тот занят, отказывает, не
# дойдя до пиров.
_wg1_move() {
    local env="${GROXY_DIR}/bridge/portals/$1/portal.env" key
    key=$(peer_field "${env}" PORTAL_PUBKEY)
    [[ -n "${key}" ]] || return 1
    wg set wg1 listen-port "$2" \
        peer "${key}" remove \
        peer "${key}" preshared-key <(peer_field "${env}" PSK) \
        endpoint "$(peer_field "${env}" PORTAL_ENDPOINT):$(peer_field "${env}" PORTAL_PORT)" \
        allowed-ips 0.0.0.0/0 persistent-keepalive 25
}

# Запомнить порт, на котором wg1 работает, чтобы он пережил перезапуск.
_wg1_keep_port() {
    [[ "$(_portal_saved_port "$1")" != "$2" ]] || return 0
    _portal_save_port "$1" "$2"
    bridge_render_wg1_conf
}

# `groxy bridge probe-portal <name>`. Проверить туннель до неактивного портала,
# ничего не переключая. Печатает порт, с которого портал ответил.
bridge_probe_portal() {
    require_root
    acquire_state_lock
    [[ $# -eq 1 && "$1" != --* ]] || die "usage: groxy bridge probe-portal <name>"
    local name="$1" port rc=0 current=''
    validate_peer_name "${name}"
    [[ -d "${GROXY_DIR}/bridge/portals/${name}" ]] \
        || die "portal '${name}' not registered (try 'bridge list-portals')"
    [[ -f "${GROXY_DIR}/bridge/current-portal" ]] \
        && current=$(<"${GROXY_DIR}/bridge/current-portal")
    # У портала одна сессия на бридж: проверка перехватила бы её у wg1.
    [[ "${current}" != "${name}" ]] \
        || die "portal '${name}' is active; use 'groxy bridge repick-port'"

    port=$(_scout_port "${name}") || rc=$?
    case "${rc}" in
        0) ;;
        1) die_code "${GROXY_EXIT_NO_PATH}" "portal '${name}' does not answer from any port" ;;
        *) die "cannot check portal '${name}'" ;;
    esac
    _portal_save_port "${name}" "${port}"
    printf '%s\n' "${port}"
}

# `groxy bridge repick-port`. Туннель до активного портала молчит — найти порт,
# с которого он отвечает, и пересадить на него wg1.
#
# Порт меняется на живом интерфейсе: адрес, маршруты, правила и сессии клиентов
# на wg0 остаются как были, перезапуска нет. Если туннель на самом деле
# работает, команда ничего не трогает и печатает `alive`.
bridge_repick_port() {
    require_root
    acquire_state_lock
    [[ $# -eq 0 ]] || die "usage: groxy bridge repick-port"
    local cfg_dir="${GROXY_DIR}/bridge" name port old rc=0
    [[ -f "${cfg_dir}/current-portal" ]] || die "no active portal selected"
    name=$(<"${cfg_dir}/current-portal")
    local portal_ip
    portal_ip=$(peer_field "${cfg_dir}/portals/${name}/portal.env" TUNNEL_PORTAL_IP)
    [[ -n "${portal_ip}" ]] || die "portal '${name}' has no TUNNEL_PORTAL_IP"
    old=$(wg show wg1 listen-port 2>/dev/null) || die "wg1 is not running"

    if _wg1_alive "${portal_ip}"; then
        log "tunnel to '${name}' answers — nothing to do"
        # Данные могли пойти уже после того, как прошлый подбор сдался. Тогда
        # рабочий порт известен только ядру, и перезапуск его потерял бы.
        _wg1_keep_port "${name}" "${old}"
        printf 'alive\n'
        return 0
    fi

    log "tunnel to '${name}' is silent on port ${old} — looking for another port"
    port=$(_scout_port "${name}" "${old}") || rc=$?
    case "${rc}" in
        0) ;;
        1) die_code "${GROXY_EXIT_NO_PATH}" "portal '${name}' does not answer from any port" ;;
        *) die "cannot check portal '${name}'" ;;
    esac

    _wg1_move "${name}" "${port}" || die "cannot move wg1 to port ${port}"
    log "wg1 moved: port ${old} → ${port}"

    local deadline=$(( SECONDS + GROXY_REPICK_CONFIRM ))
    while (( SECONDS < deadline )); do
        if _wg1_alive "${portal_ip}" 1; then
            # Запоминаем только порт, по которому пошли данные.
            _wg1_keep_port "${name}" "${port}"
            log "tunnel to '${name}' is back"
            printf '%s\n' "${port}"
            return 0
        fi
        sleep 0.3
    done
    # Сохранённый порт пробуется первым. Раз данных он не несёт, следующий
    # подбор не должен снова начинать с него.
    if [[ "$(_portal_saved_port "${name}")" == "${port}" ]]; then
        rm -f "${cfg_dir}/portals/${name}/listen-port"
    fi
    die_code "${GROXY_EXIT_NO_PATH}" \
        "port ${port} got a handshake, but wg1 still carries no data"
}
