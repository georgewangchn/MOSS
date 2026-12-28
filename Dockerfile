# MOSS 镜像（M5 #34）——自带 JRE（HermiT 推理可用），非 root 运行。
# 构建前提：build/wheels 已由 scripts/bundle.sh 准备好（moss wheel + 锁定依赖的
# manylinux wheelhouse）——本 Dockerfile 只做离线安装，构建机之外不需要网络。
# 无 JRE 的精简变体见 Dockerfile-slim（reasoner 降级 Python-Fallback，功能完整）。

# JRE 取自官方镜像（不依赖发行版包名）
FROM eclipse-temurin:17-jre AS jre

FROM python:3.12-slim

COPY --from=jre /opt/java/openjdk /opt/java/openjdk
ENV JAVA_HOME=/opt/java/openjdk \
    PATH="/opt/java/openjdk/bin:${PATH}"

WORKDIR /app

# 离线 wheelhouse：moss 自身 wheel + requirements.lock 锁定的依赖
COPY build/wheels /wheels
RUN pip install --no-index --find-links=/wheels "moss[agent]" \
    && pip cache purge

# 工作区固定 /data（compose 挂卷；= MOSS_HOME）
ENV MOSS_HOME=/data
RUN useradd -r -m moss \
    && mkdir -p /data \
    && chown -R moss:moss /data
USER moss
VOLUME /data
EXPOSE 8000

# down 才非零；degraded（无 Java/无 LLM）是预期运行态
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD ["python", "-m", "moss.healthcheck"]

CMD ["moss", "serve"]
