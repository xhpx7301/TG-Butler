#!/usr/bin/env bash
# Deploy or reuse local FlareSolverr on 127.0.0.1:8191 for NodeSeek Cloudflare verification.
set -Eeuo pipefail

flaresolverr_log() { printf '[tg-butler] %s\n' "$*"; }
flaresolverr_die() { printf '错误：%s\n' "$*" >&2; exit 1; }

flaresolverr_ready() {
    local health_file
    health_file="$(mktemp)"
    # shellcheck disable=SC2064
    trap "rm -f -- '$health_file'" RETURN
    curl --noproxy '*' --fail --silent --max-time 3 http://127.0.0.1:8191/ -o "$health_file" || return 1
    python3 - "$health_file" <<'PY'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as stream:
        value = json.load(stream)
    assert isinstance(value, dict) and "flaresolverr" in str(value.get("msg", "")).lower()
except (OSError, ValueError, AssertionError):
    sys.exit(1)
PY
}

deploy_flaresolverr() {
    local container="tg-butler-flaresolverr"
    local image="ghcr.io/flaresolverr/flaresolverr:latest"

    if [[ "${TG_BUTLER_INSTALL_FLARESOLVERR:-1}" == "0" ]]; then
        flaresolverr_log "跳过本机 FlareSolverr 部署（TG_BUTLER_INSTALL_FLARESOLVERR=0）；可使用已有远端服务或 cloudscraper。"
        return 0
    fi
    if flaresolverr_ready; then
        flaresolverr_log "已有本机 FlareSolverr 服务就绪（127.0.0.1:8191），复用原服务，不更改已有容器和镜像。"
        return 0
    fi
    if ! command -v docker >/dev/null 2>&1; then
        flaresolverr_log "正在安装 Docker 以运行 FlareSolverr。"
        if apt-cache show docker-ce >/dev/null 2>&1; then
            DEBIAN_FRONTEND=noninteractive apt-get install -y docker-ce docker-ce-cli containerd.io
        else
            DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io
        fi
    fi
    systemctl enable --now docker.service >/dev/null 2>&1 || systemctl enable --now docker >/dev/null 2>&1 || true
    docker info >/dev/null 2>&1 || flaresolverr_die "Docker 未就绪，无法自动部署 FlareSolverr。"

    if docker container inspect "$container" >/dev/null 2>&1; then
        if [[ "$(docker inspect --format '{{index .Config.Labels "io.tgbutler.managed"}}' "$container")" != "true" ]]; then
            flaresolverr_die "容器 $container 已存在但不属于 TG-Butler，未修改，请处理命名冲突。"
        fi
        docker start "$container" >/dev/null || flaresolverr_die "FlareSolverr 容器启动失败，请检查 8191 端口占用和 Docker 日志。"
    else
        flaresolverr_log "正在下载官方 FlareSolverr 镜像（首次安装可能需要几分钟）。"
        docker pull "$image" || flaresolverr_die "FlareSolverr 镜像下载失败，请检查服务器到 ghcr.io 的网络后重试（或设置 TG_BUTLER_INSTALL_FLARESOLVERR=0 跳过）。"
        docker run -d --name "$container" --label io.tgbutler.managed=true \
            --restart unless-stopped --shm-size=256m \
            -p 127.0.0.1:8191:8191 -e LOG_LEVEL=info -e TZ=Asia/Shanghai \
            -e TEST_URL=https://example.com "$image" >/dev/null \
            || flaresolverr_die "FlareSolverr 部署失败，请检查 8191 端口和 Docker 日志。"
    fi

    flaresolverr_log "正在等待 FlareSolverr 浏览器初始化。"
    local attempt
    for attempt in $(seq 1 60); do
        if flaresolverr_ready; then
            flaresolverr_log "FlareSolverr 已就绪：http://127.0.0.1:8191/v1（仅本机可访问，已设置容器自动重启）。"
            return 0
        fi
        sleep 2
    done
    flaresolverr_die "FlareSolverr 初始化超时。查看：docker logs --tail 80 $container"
}

main() {
    if [[ "${1:-}" == --help || "${1:-}" == -h ]]; then
        printf '用法：sudo bash /opt/tg-butler/deploy/install-flaresolverr.sh\n部署或复用本机 FlareSolverr 容器（仅监听 127.0.0.1:8191）。设置 TG_BUTLER_INSTALL_FLARESOLVERR=0 可跳过。\n'
        return 0
    fi
    [[ $# -eq 0 ]] || flaresolverr_die "不支持的参数：$1"
    [[ "$EUID" -eq 0 ]] || flaresolverr_die "需要 root 或 sudo 权限。"
    deploy_flaresolverr
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
