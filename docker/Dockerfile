# BotHeart 主服务镜像
# 基于 Python 3.12 slim 精简基础镜像
FROM python:3.12-slim

# 工作目录
WORKDIR /app

# 环境变量：日志实时输出、容器内不写 __pycache__
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# 拷贝依赖声明（先于源码，利用 Docker 层缓存加速重建）
COPY pyproject.toml ./
# 拷贝源码包（不包含运行时数据 data/）
COPY botheart/ ./botheart/
# 拷贝部署目录（含 Dockerfile.sandbox / docker-compose.yml 等）
COPY docker/ ./docker/

# 安装项目及其全部依赖（--no-cache-dir 避免镜像膨胀）
RUN pip install --no-cache-dir .

# 对外端口：Web 管理面板 / uvicorn
EXPOSE 8080

# 入口：uvicorn 启动 FastAPI 应用
# 注意：botheart/main.py 由主开发在集成阶段提供，此处先按契约写好 CMD
CMD ["uvicorn", "botheart.main:app", "--host", "0.0.0.0", "--port", "8080"]
