#!/usr/bin/env bash
# Подбор порта на настоящем WireGuard: два сетевых пространства, между ними
# «провайдер», который пропускает UDP только с части портов отправителя.
#
# Нужны Linux, root, wireguard-tools, nftables, iptables, ipset. На машине с
# чем-то из этого не хватает — запускать в контейнере:
#   docker run --rm --privileged -v "$PWD:/w:ro" alpine:3.20 sh -c \
#     'apk add -q bash wireguard-tools nftables iptables ipset iproute2 \
#      iputils util-linux coreutils iproute2-tc && bash /w/tests/bridge-ports-netns.sh'
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
for tool in ip wg wg-quick nft iptables ipset ping flock; do
    command -v "${tool}" >/dev/null || { echo "ПРОПУЩЕНО: нет ${tool}"; exit 0; }
done
[[ "$(uname)" == Linux && ${EUID} -eq 0 ]] || { echo "ПРОПУЩЕНО: нужен root на Linux"; exit 0; }

T="$(mktemp -d)"
BR="gxbr$$"; P1="gxpa$$"; P2="gxpb$$"
cleanup() {
    for ns in "${BR}" "${P1}" "${P2}"; do ip netns del "${ns}" 2>/dev/null; done
    rm -rf "${T}"
}
trap cleanup EXIT

pass=0; fail=0
check() {
    if [[ "$2" == "$3" ]]; then printf '  ok   %s\n' "$1"; pass=$((pass + 1))
    else printf '  FAIL %s: want %q, got %q\n' "$1" "$2" "$3"; fail=$((fail + 1)); fi
}
br() { ip netns exec "${BR}" "$@"; }

# Намеренно меньше пятнадцати секунд, за которые WireGuard сам заметил бы, что
# сессию перехватила проверка порта.
export GROXY_REPICK_CONFIRM=4
export GROXY_DIR="${T}/groxy" GROXY_WG_DIR="${T}/wg" GROXY_LOCK="${T}/lock"
mkdir -p "${GROXY_DIR}/bridge/portals" "${GROXY_WG_DIR}" "${T}/bin"
( umask 077; wg genkey > "${GROXY_DIR}/bridge/private.key" )
BRPUB="$(wg pubkey < "${GROXY_DIR}/bridge/private.key")"

# --- топология: бридж с двумя кабелями, по порталу на каждом ---------------
ip netns add "${BR}"; br ip link set lo up
make_portal() {   # ns имя третий_октет внешний_порт адрес_бриджа_в_туннеле
    local ns="$1" name="$2" oct="$3" port="$4" brip="$5" key psk
    ip netns add "${ns}"
    ip -n "${BR}" link add "e${oct}" type veth peer name e0 netns "${ns}"
    ip -n "${BR}" addr add "10.9.${oct}.1/24" dev "e${oct}"; ip -n "${BR}" link set "e${oct}" up
    ip -n "${ns}" addr add "10.9.${oct}.2/24" dev e0; ip -n "${ns}" link set e0 up
    ip -n "${ns}" link set lo up
    key="$(wg genkey)"; psk="$(wg genpsk)"
    ip -n "${ns}" link add wg0 type wireguard
    ip netns exec "${ns}" wg set wg0 listen-port "${port}" private-key <(echo "${key}") \
        peer "${BRPUB}" preshared-key <(echo "${psk}") allowed-ips "${brip}/32"
    ip -n "${ns}" addr add 10.77.77.1/24 dev wg0; ip -n "${ns}" link set wg0 up
    ip netns exec "${ns}" nft -f - <<X
table inet isp { chain pre { type filter hook prerouting priority raw; }; }
X
    mkdir -p "${GROXY_DIR}/bridge/portals/${name}"
    cat > "${GROXY_DIR}/bridge/portals/${name}/portal.env" <<X
PORTAL_NAME=${name}
PORTAL_ENDPOINT=10.9.${oct}.2
PORTAL_PORT=${port}
PORTAL_PUBKEY=$(wg pubkey <<<"${key}")
PSK=${psk}
TUNNEL_SUBNET=10.77.77.0/24
TUNNEL_PORTAL_IP=10.77.77.1
TUNNEL_BRIDGE_IP=${brip}
X
}
make_portal "${P1}" alpha 1 51901 10.77.77.2
make_portal "${P2}" beta 2 51902 10.77.77.4
# Правило «провайдера» перед порталом: $2 — выражение nft или пусто.
isp() {
    ip netns exec "$1" nft flush chain inet isp pre
    [[ -z "$2" ]] || ip netns exec "$1" nft add rule inet isp pre "$2"
}

# --- окружение wg-quick ----------------------------------------------------
grep -q vpn2 /etc/iproute2/rt_tables 2>/dev/null \
    || { mkdir -p /etc/iproute2; echo '200 vpn2' >> /etc/iproute2/rt_tables; }
br ipset create vpn_domains hash:net; br ipset create ru_cidrs hash:net
br ip link add wg0 type dummy
cat > "${T}/bin/systemctl" <<X
#!/bin/bash
case "\$1" in
    is-active) ip link show wg1 >/dev/null 2>&1 ;;
    enable) ;;
    start) wg-quick up ${GROXY_WG_DIR}/wg1.conf >>${T}/quick.log 2>&1 ;;
    restart) wg-quick down ${GROXY_WG_DIR}/wg1.conf >>${T}/quick.log 2>&1
             wg-quick up ${GROXY_WG_DIR}/wg1.conf >>${T}/quick.log 2>&1 ;;
esac
X
chmod +x "${T}/bin/systemctl"; export PATH="${T}/bin:${PATH}"
groxy() { br bash "${REPO}/groxy" bridge "$@" 2>>"${T}/log"; }
port_now() { br wg show wg1 listen-port; }
tunnel() { br ping -c1 -W1 -q -I wg1 10.77.77.1 >/dev/null 2>&1 && echo yes || echo no; }
active() { cat "${GROXY_DIR}/bridge/current-portal" 2>/dev/null; }

# Пускать только порты, кратные четырём: четверть, как на бридже 25.12.
QUARTER='meta l4proto udp udp sport & 3 != 0 drop'
ALL='meta l4proto udp drop'

echo "== первое переключение подбирает порт =="
isp "${P1}" "${QUARTER}"
groxy use-portal alpha; check "код 0" 0 $?
check "активен alpha" alpha "$(active)"
check "порт из рабочих" 0 $(( $(port_now) % 4 ))
check "порт сохранён" "$(port_now)" "$(cat "${GROXY_DIR}/bridge/portals/alpha/listen-port")"
for _ in 1 2 3 4 5 6 7 8; do [[ "$(tunnel)" == yes ]] && break; done
check "туннель несёт данные" yes "$(tunnel)"
check "служебный интерфейс убран" 1 "$(br ip link show wgscout >/dev/null 2>&1; echo $?)"

echo "== порт перестал проходить: repick =="
OLD="$(port_now)"; IDX="$(br cat /sys/class/net/wg1/ifindex)"
isp "${P1}" 'meta l4proto udp udp sport & 3 != 1 drop'
check "туннель умер" no "$(tunnel)"
out="$(groxy repick-port)"; check "код 0" 0 $?
check "напечатан новый порт" "$(port_now)" "${out}"
check "порт сменился" yes "$([[ "${out}" != "${OLD}" ]] && echo yes)"
check "порт из рабочих" 1 $(( $(port_now) % 4 ))
check "данные пошли" yes "$(tunnel)"
check "пир ровно один" 1 "$(br wg show wg1 peers | wc -l | tr -d ' ')"
check "весь трафик в туннель" 0.0.0.0/0 "$(br wg show wg1 allowed-ips | cut -f2)"
check "интерфейс не пересоздавался" "${IDX}" "$(br cat /sys/class/net/wg1/ifindex)"
check "порт попал в wg1.conf" 1 "$(grep -c "listen-port ${out} " "${GROXY_WG_DIR}/wg1.conf")"

echo "== handshake есть, данных нет: порт не запоминаем =="
# Пропускаем только рукопожатие (типы 1-3), пакеты данных (тип 4) теряются.
SAVED="$(cat "${GROXY_DIR}/bridge/portals/alpha/listen-port")"
isp "${P1}" 'udp dport 51901 @th,64,8 4 drop'
groxy repick-port >/dev/null; check "код 12" 12 $?
check "сохранённый порт прежний" "${SAVED}" "$(cat "${GROXY_DIR}/bridge/portals/alpha/listen-port")"
isp "${P1}" 'meta l4proto udp udp sport & 3 != 1 drop'
groxy repick-port >/dev/null; check "починилось" "0 yes" "$? $(tunnel)"
check "рабочий порт запомнен" "$(port_now)" "$(cat "${GROXY_DIR}/bridge/portals/alpha/listen-port")"

echo "== данные пошли после неудачного подбора: порт всё равно запомнен =="
isp "${P1}" 'udp dport 51901 @th,64,8 4 drop'
groxy repick-port >/dev/null; check "код 12" 12 $?
groxy repick-port >/dev/null
check "порт без данных больше не первый" 1 "$([[ -e "${GROXY_DIR}/bridge/portals/alpha/listen-port" ]]; echo $?)"
isp "${P1}" ''
check "туннель жив" alive "$(groxy repick-port)"
check "порт запомнен" "$(port_now)" "$(cat "${GROXY_DIR}/bridge/portals/alpha/listen-port")"
check "и попал в wg1.conf" 1 "$(grep -c "listen-port $(port_now) " "${GROXY_WG_DIR}/wg1.conf")"

echo "== живой туннель repick не трогает =="
OLD="$(port_now)"
check "напечатано alive" alive "$(groxy repick-port)"
check "порт прежний" "${OLD}" "$(port_now)"

echo "== перезапуск держит найденный порт =="
br systemctl restart wg-quick@wg1
check "порт тот же" "${OLD}" "$(port_now)"
check "keepalive включён" 25 "$(br wg show wg1 persistent-keepalive | cut -f2)"

echo "== запуск с сохранённым портом не теряет первый handshake =="
# Без задержки на канале ошибка не видна: ответ успевает прийти раньше PostUp.
if ip netns exec "${P1}" tc qdisc add dev e0 root netem delay 50ms 2>/dev/null; then
    br systemctl restart wg-quick@wg1
    br ping -c1 -W1 -q -I wg1 10.77.77.1 >/dev/null 2>&1
    check "данные идут в первую же секунду" yes "$(tunnel)"
    ip netns exec "${P1}" tc qdisc del dev e0 root
else
    echo "  ПРОПУЩЕНО: нет tc netem"
fi

echo "== занятый порт не мешает интерфейсу подняться =="
br wg-quick down "${GROXY_WG_DIR}/wg1.conf" >/dev/null 2>&1
br ip link add wgbusy type wireguard; br wg set wgbusy listen-port "${OLD}"; br ip link set wgbusy up
br wg-quick up "${GROXY_WG_DIR}/wg1.conf" >"${T}/busy.log" 2>&1; check "wg-quick поднялся" 0 $?
check "маршрут на месте" 1 "$(br ip route show table vpn2 | grep -c 'default dev wg1')"
br ip link del wgbusy
br systemctl restart wg-quick@wg1

echo "== на глухой портал не переключаемся =="
isp "${P2}" "${ALL}"; IDX="$(br cat /sys/class/net/wg1/ifindex)"
export GROXY_SCOUT_TRIES=4
groxy use-portal beta; check "код 12" 12 $?
check "остались на alpha" alpha "$(active)"
check "wg1 не перезапускался" "${IDX}" "$(br cat /sys/class/net/wg1/ifindex)"
groxy probe-portal beta >/dev/null; check "probe-portal: код 12" 12 $?
groxy use-portal beta --force; check "--force переключает" "0 beta" "$? $(active)"
groxy repick-port >/dev/null; check "repick на глухом: код 12" 12 $?

echo "== портал ожил: проверка в стороне от wg1 =="
isp "${P1}" ''; isp "${P2}" ''; unset GROXY_SCOUT_TRIES
groxy repick-port >/dev/null; check "beta починился" yes "$(tunnel)"
HS="$(port_now)"
out="$(groxy probe-portal alpha)"; check "alpha отвечает" 0 $?
check "wg1 проверкой не задет" "${HS} yes beta" "$(port_now) $(tunnel) $(active)"
groxy probe-portal beta >/dev/null; check "активный портал так не проверяют" 1 $?
groxy use-portal alpha; check "взят проверенный порт" "${out}" "$(port_now)"

echo "== сломанная проверка не запрещает переключение =="
cat > "${T}/bin/ip" <<X
#!/bin/bash
[[ "\$*" == "link add wgscout"* ]] && exit 1
exec $(command -v ip) "\$@"
X
chmod +x "${T}/bin/ip"; hash -r
groxy use-portal beta; check "переключились без проверки" "0 beta" "$? $(active)"
rm "${T}/bin/ip"; hash -r

echo
[[ ${fail} -eq 0 ]] || { echo "--- log"; tail -40 "${T}/log"; tail -20 "${T}/quick.log"; cat "${T}/busy.log"; }
echo "прошло: ${pass}, упало: ${fail}"
[[ ${fail} -eq 0 ]]
