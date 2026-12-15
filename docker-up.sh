#!/usr/bin/env bash
# 构建并启动 simple-agent 容器；会话、模型配置与 MCP 配置都挂到宿主机。
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd -P)
CONTAINER=$(cd "$ROOT/../.." && pwd -P)
NAME=simple-agent
IMAGE=simple-agent:local
PROXY=${SIMPLE_AGENT_PROXY-http://172.20.0.1:7890}
MODELS_DIR=${SIMPLE_AGENT_MODELS_DIR:-$HOME/.pi/agent}
MCP_DIR=${SIMPLE_AGENT_MCP_DIR:-$CONTAINER/.pi}

if [ ! -f "$MODELS_DIR/models.json" ]; then
  echo "缺少模型配置：$MODELS_DIR/models.json" >&2
  exit 1
fi
mkdir -p "$ROOT/.tmp"

echo "构建镜像 $IMAGE"
docker build \
  --build-arg HTTP_PROXY="$PROXY" \
  --build-arg HTTPS_PROXY="$PROXY" \
  --build-arg NO_PROXY="localhost,127.0.0.1,172.20.0.1" \
  -t "$IMAGE" "$ROOT"

# 每次启动都用当前镜像重建容器；会话在挂载的 .tmp 里，不会丢。
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" --restart unless-stopped --network host \
  -e BIOAGENT_MCP_CONFIG=/config/mcp.json \
  -e HTTP_PROXY="$PROXY" -e HTTPS_PROXY="$PROXY" \
  -e NO_PROXY=localhost,127.0.0.1,172.20.0.1 \
  -v "$MODELS_DIR:/root/.pi/agent:ro" \
  -v "$MCP_DIR:/config:ro" \
  -v "$ROOT/.tmp:/app/.tmp" \
  "$IMAGE" >/dev/null

code=""
for i in $(seq 1 30); do
  code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8765/ 2>/dev/null || true)
  if [ "$code" = "200" ]; then
    break
  fi
  sleep 1
done
if [ "$code" != "200" ]; then
  echo "服务未就绪，查看日志：docker logs $NAME" >&2
  docker logs --tail 20 "$NAME" >&2 || true
  exit 1
fi
ip=$(hostname -I | awk '{print $1}')
echo "URL: http://$ip:8765"
