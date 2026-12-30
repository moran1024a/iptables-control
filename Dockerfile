FROM --platform=$BUILDPLATFORM golang:1.27.3-alpine AS agent-build
WORKDIR /src
COPY agent/active/go.mod agent/active/go.sum ./
RUN go mod download
COPY agent/active/*.go ./
COPY agent/active/relay ./relay
COPY agent/active/cmd ./cmd
RUN mkdir /out && for arch in amd64 arm64; do \
    CGO_ENABLED=0 GOOS=linux GOARCH=$arch go build -trimpath -ldflags='-s -w' -o /out/ictl-active-linux-$arch . && \
    CGO_ENABLED=0 GOOS=linux GOARCH=$arch go build -trimpath -ldflags='-s -w' -o /out/ictl-relay-linux-$arch ./cmd/ictl-relay || exit 1; \
    done
COPY agent/wake /wake
RUN cd /wake && for arch in amd64 arm64; do \
    CGO_ENABLED=0 GOOS=linux GOARCH=$arch go build -trimpath -ldflags='-s -w' -o /out/ictl-wake-linux-$arch .; \
    done

FROM --platform=$BUILDPLATFORM node:24-alpine AS web-build
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN ICTL_WEB_OUT=/out npm run build

# 隧道转发使用的 Xray：按组件清单固定版本并校验 sha256，由 Agent 从服务端下载。
FROM --platform=$BUILDPLATFORM python:3.12-alpine AS xray-fetch
COPY server/components.json deploy/fetch-xray.py /src/
RUN python3 /src/fetch-xray.py /src/components.json /out

FROM python:3.12-alpine

LABEL org.opencontainers.image.source="https://github.com/moran1024a/iptables-control"
LABEL org.opencontainers.image.description="ictl server: nftables / iptables 转发管理面板"

RUN apk add --no-cache openssl

WORKDIR /app
COPY server/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY server/*.py server/components.json server/schema.sql ./
COPY --from=web-build /out/ ./web/
COPY agent/passive.sh agent/manage.sh agent/control.sh agent/wake.sh ./agent/
COPY --from=agent-build /out/ ./assets/
COPY --from=xray-fetch /out/ ./assets/

ENV ICTL_DB=/data/ictl.db \
    PYTHONUNBUFFERED=1

VOLUME /data
EXPOSE 8730

CMD ["python3", "/app/ictl-server.py", "serve"]
