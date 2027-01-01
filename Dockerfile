FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --uid 990 --home-dir /var/lib/wol-llm-proxy --shell /usr/sbin/nologin wol-llm-proxy \
 && install -d -o wol-llm-proxy -g wol-llm-proxy -m 0750 /var/lib/wol-llm-proxy

COPY pyproject.toml /src/
COPY wol_llm_proxy /src/wol_llm_proxy
RUN pip install --no-cache-dir /src && rm -rf /src

USER wol-llm-proxy
ENV WOL_LLM_PROXY_CONFIG=/var/lib/wol-llm-proxy/config.yaml PYTHONUNBUFFERED=1
# Config, SSH key, state and cache: everything that must survive an update.
VOLUME /var/lib/wol-llm-proxy

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s CMD ["wol-llm-proxy", "healthcheck"]
ENTRYPOINT ["wol-llm-proxy"]
CMD ["run", "--init"]
