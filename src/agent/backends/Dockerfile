FROM python:3.12

# Use HTTPS and retain downloaded packages in BuildKit's cache across retries.
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && rm -f /etc/apt/apt.conf.d/docker-clean

# Install system dependencies for Chinese charts and Office rendering.
RUN --mount=type=cache,id=analysis-apt-packages,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=analysis-apt-lists,target=/var/lib/apt/lists,sharing=locked \
    apt-get -o Acquire::Retries=5 update \
    && apt-get -o Acquire::Retries=5 -o Acquire::https::Timeout=60 install -y --no-install-recommends \
    fontconfig \
    fonts-noto-cjk \
    fonts-liberation \
    libreoffice-calc \
    libreoffice-impress \
    poppler-utils \
    chromium \
    nodejs \
    npm

# Install Python libraries used by the analysis, chart, xlsx and pptx skills.
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install --retries 5 --timeout 60 \
    numpy pandas scipy scikit-learn \
    matplotlib seaborn plotly kaleido Pillow \
    openpyxl python-pptx "markitdown[xlsx,pptx]" \
    pymupdf pypdf pdf2image defusedxml lxml

# Install the JavaScript libraries used by the PPT skill.
RUN --mount=type=cache,target=/root/.npm \
    npm install --fetch-retries=5 --prefix /opt/analysis-node \
    pptxgenjs react react-dom react-icons sharp

ENV MPLBACKEND=Agg
ENV NODE_PATH=/opt/analysis-node/node_modules
