# `botheart-node` — BotHeart 官方分支节点代理（Go 单二进制，无 CGO）

遵循 `protocol/v1/specification.md`：只承担安全反向隧道、本地白名单 HTTP 服务映射、本地授权与健康上报，不含业务逻辑。

## 交叉编译（无 CGO，拷贝即跑）

```bash
cd node
# Windows amd64
CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go build -trimpath -ldflags="-s -w" -o dist/botheart-node-windows-amd64.exe ./cmd/botheart-node

# Linux amd64 / arm64
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags="-s -w" -o dist/botheart-node-linux-amd64 ./cmd/botheart-node
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -trimpath -ldflags="-s -w" -o dist/botheart-node-linux-arm64 ./cmd/botheart-node
```

## 跨语言协议测试

```bash
cd node
go test ./...
```

`internal/protocol/protocol_test.go` 直接消费仓库根目录共享黄金语料 `protocol/v1/fixtures/valid_and_invalid.json`，与 Python Hub 单测保持强一致。
