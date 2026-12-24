ARG BUILD_FROM=ghcr.io/home-assistant/amd64-base-debian:bookworm
FROM ${BUILD_FROM}

ENV LANG=C.UTF-8 \
    DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    HOME=/data \
    PATH="/data/.local/bin:/root/.local/bin:/usr/local/bin:${PATH}"

# Dependencias del sistema (Debian Bookworm tiene glibc >= 2.36, compatible con agy CLI)
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      git \
      jq \
      ripgrep \
      less \
      python3 \
      python3-pip \
      python3-venv \
    && rm -rf /var/lib/apt/lists/*

# Instalar dependencias Python del servidor web liviano
COPY requirements.txt /opt/antigravity/requirements.txt
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir -r /opt/antigravity/requirements.txt

# Instalar Antigravity CLI oficial (en /usr/local/bin o en /opt para que sobreviva a /data mount)
RUN HOME=/tmp/agy_install bash -c 'curl -fsSL https://antigravity.google/cli/install.sh | bash' \
    && if [ -x /tmp/agy_install/.local/bin/agy ]; then \
         cp /tmp/agy_install/.local/bin/agy /usr/local/bin/agy; \
       elif [ -x /root/.local/bin/agy ]; then \
         cp /root/.local/bin/agy /usr/local/bin/agy; \
       fi \
    && chmod +x /usr/local/bin/agy \
    && rm -rf /tmp/agy_install

# Copiar aplicación web
COPY app/ /opt/antigravity/app/
COPY run.sh /run.sh
RUN chmod a+x /run.sh

EXPOSE 8099

CMD ["/run.sh"]
