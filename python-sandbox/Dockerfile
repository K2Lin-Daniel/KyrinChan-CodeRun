# Stage 1: Builder
ARG PYTHON_IMAGE=python:3.11.14-slim-bookworm
FROM ${PYTHON_IMAGE} AS builder

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV CFLAGS="-O3"
ENV CXXFLAGS="-O3"

WORKDIR /build

# Install build dependencies
RUN apt-get update && \
    apt-get install -y --no-install-recommends build-essential gcc && \
    rm -rf /var/lib/apt/lists/*

# Copy requirements and install them into a virtual environment
COPY app/requirements.txt .
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Upgrade pip and install requirements without leaving wheel caches
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt


# Stage 2: Ephemeris & font downloader
FROM ${PYTHON_IMAGE} AS ephemeris_downloader

ARG FONTSOURCE_OUTFIT_VERSION=5.3.0
ARG FONTSOURCE_NOTO_SANS_SC_VERSION=5.3.1
ARG SYMBOLA_COMMIT=0fdcdd10ca2c15e03b1d06cc1a80d68fbab258f4
ARG FONTTOOLS_VERSION=4.68.0

WORKDIR /ephemeris
RUN apt-get update && \
    apt-get install -y --no-install-recommends curl ca-certificates && \
    rm -rf /var/lib/apt/lists/*
RUN curl -sS -L -f -o de440.bsp https://ssd.jpl.nasa.gov/ftp/eph/planets/bsp/de440.bsp && \
    curl -sS -L -f -o de421.bsp https://ssd.jpl.nasa.gov/ftp/eph/planets/bsp/de421.bsp

# Create separate directories for downloaded source fonts and merged output fonts
RUN mkdir -p raw_fonts fonts

# Download pinned static Outfit fonts (avoiding variable font incompatibility in matplotlib)
RUN curl -sS -L -f -o raw_fonts/Outfit-Regular.ttf "https://cdn.jsdelivr.net/fontsource/fonts/outfit@${FONTSOURCE_OUTFIT_VERSION}/latin-400-normal.ttf" && \
    curl -sS -L -f -o raw_fonts/Outfit-Bold.ttf "https://cdn.jsdelivr.net/fontsource/fonts/outfit@${FONTSOURCE_OUTFIT_VERSION}/latin-700-normal.ttf"

# Download pinned static Noto Sans SC Chinese fonts (avoiding TTC packaging issues in matplotlib)
RUN curl -sS -L -f -o raw_fonts/NotoSansSC-Regular.ttf "https://cdn.jsdelivr.net/fontsource/fonts/noto-sans-sc@${FONTSOURCE_NOTO_SANS_SC_VERSION}/chinese-simplified-400-normal.ttf" && \
    curl -sS -L -f -o raw_fonts/NotoSansSC-Bold.ttf "https://cdn.jsdelivr.net/fontsource/fonts/noto-sans-sc@${FONTSOURCE_NOTO_SANS_SC_VERSION}/chinese-simplified-700-normal.ttf"

# Download pinned static Symbola font for vector-based symbol/emoji fallback
RUN curl -sS -L -f -o raw_fonts/Symbola.ttf "https://raw.githubusercontent.com/ChiefMikeK/ttf-symbola/${SYMBOLA_COMMIT}/Symbola.ttf"

# Install pinned fonttools and build both Regular (400) and Bold (700) merged SandboxFont files
RUN pip install --no-cache-dir "fonttools==${FONTTOOLS_VERSION}"
COPY merge_fonts.py .
RUN python merge_fonts.py --family SandboxFont --subfamily Regular --weight 400 fonts/SandboxFont.ttf raw_fonts/Outfit-Regular.ttf raw_fonts/NotoSansSC-Regular.ttf raw_fonts/Symbola.ttf && \
    python merge_fonts.py --family SandboxFont --subfamily Bold --weight 700 fonts/SandboxFont-Bold.ttf raw_fonts/Outfit-Bold.ttf raw_fonts/NotoSansSC-Bold.ttf raw_fonts/Symbola.ttf


# Stage 3: Runtime
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    VECLIB_MAXIMUM_THREADS=1 \
    NUMEXPR_NUM_THREADS=1 \
    MALLOC_ARENA_MAX=2 \
    SANDBOX_FONT_DIR="/usr/share/fonts/truetype/custom" \
    SANDBOX_FONT_FAMILY="SandboxFont" \
    SANDBOX_FONT_PATH="/usr/share/fonts/truetype/custom/SandboxFont.ttf" \
    SANDBOX_FONT_BOLD_PATH="/usr/share/fonts/truetype/custom/SandboxFont-Bold.ttf" \
    SANDBOX_MPL_PREBUILT_DIR="/home/sandboxuser/.matplotlib"

# Create a non-root user
RUN useradd -m -s /bin/bash sandboxuser

# Install fontconfig
RUN apt-get update && \
    apt-get install -y --no-install-recommends fontconfig && \
    rm -rf /var/lib/apt/lists/*

# Copy only the merged SandboxFont binaries (no raw source fonts or duplicate mpl-data copy)
COPY --from=ephemeris_downloader /ephemeris/fonts /usr/share/fonts/truetype/custom

# Install fontconfig alias mappings and verify system font resolution
COPY fontconfig/local.conf /etc/fonts/local.conf
RUN chmod -R a+rX "${SANDBOX_FONT_DIR}" && \
    chmod 644 /etc/fonts/local.conf && \
    fc-cache -fv && \
    for pair in \
        "sans-serif=${SANDBOX_FONT_PATH}" \
        "sans-serif:bold=${SANDBOX_FONT_BOLD_PATH}" \
        "SimHei=${SANDBOX_FONT_PATH}" \
        "Microsoft YaHei:bold=${SANDBOX_FONT_BOLD_PATH}" \
        "Arial=${SANDBOX_FONT_PATH}"; do \
        query="${pair%%=*}"; \
        expected="${pair#*=}"; \
        actual="$(fc-match -f '%{file}\n' "${query}")"; \
        echo "fc-match ${query} -> ${actual}"; \
        test "${actual}" = "${expected}"; \
    done

# Copy the virtual environment from the builder stage
COPY --from=builder /opt/venv /opt/venv

# Configure default fonts via matplotlibrc, prewarm cache, and verify zero-rebuild reuse
# This layer is run before application code copy so it is cached in GHA when code changes
RUN mkdir -p "${SANDBOX_MPL_PREBUILT_DIR}" && \
    printf 'font.family: sans-serif\nfont.sans-serif: %s, DejaVu Sans, Arial, Helvetica, sans-serif\naxes.unicode_minus: False\n' "${SANDBOX_FONT_FAMILY}" > "${SANDBOX_MPL_PREBUILT_DIR}/matplotlibrc" && \
    python -c "import matplotlib, shutil; shutil.rmtree(matplotlib.get_cachedir(), ignore_errors=True)" && \
    printf '%s\n' \
        'import glob, os, shutil, subprocess, sys, tempfile' \
        'import matplotlib' \
        'import matplotlib.font_manager as fm' \
        'import matplotlib.pyplot as plt' \
        'prebuilt = os.environ["SANDBOX_MPL_PREBUILT_DIR"]' \
        'assert os.path.realpath(matplotlib.get_cachedir()) == os.path.realpath(prebuilt), matplotlib.get_cachedir()' \
        'fontlists = sorted(glob.glob(os.path.join(prebuilt, "fontlist-v*.json")))' \
        'assert fontlists, f"Missing fontlist cache in {prebuilt}"' \
        'fam = os.environ["SANDBOX_FONT_FAMILY"]' \
        'exp_reg = os.path.realpath(os.environ["SANDBOX_FONT_PATH"])' \
        'exp_bold = os.path.realpath(os.environ["SANDBOX_FONT_BOLD_PATH"])' \
        'got_reg = os.path.realpath(fm.findfont(fm.FontProperties(family=fam, weight="normal"), fallback_to_default=False))' \
        'got_bold = os.path.realpath(fm.findfont(fm.FontProperties(family=fam, weight="bold"), fallback_to_default=False))' \
        'assert got_reg == exp_reg, f"normal: {got_reg} != {exp_reg}"' \
        'assert got_bold == exp_bold, f"bold: {got_bold} != {exp_bold}"' \
        'with tempfile.TemporaryDirectory() as tmp_dir:' \
        '    [shutil.copyfile(os.path.join(prebuilt, n), os.path.join(tmp_dir, n)) for n in os.listdir(prebuilt) if os.path.isfile(os.path.join(prebuilt, n))]' \
        '    tmp_lists = sorted(glob.glob(os.path.join(tmp_dir, "fontlist-v*.json")))' \
        '    assert len(tmp_lists) == len(fontlists)' \
        '    before = [os.stat(p).st_mtime_ns for p in tmp_lists]' \
        '    env = dict(os.environ, MPLBACKEND="Agg", MPLCONFIGDIR=tmp_dir)' \
        '    subprocess.check_call([sys.executable, "-c", "import os, sys, matplotlib, matplotlib.pyplot as plt; assert os.path.realpath(matplotlib.get_cachedir()) == os.path.realpath(sys.argv[1])", tmp_dir], env=env)' \
        '    after = [os.stat(p).st_mtime_ns for p in tmp_lists]' \
        '    assert before == after, f"Font cache rebuilt unexpectedly: {before} -> {after}"' \
        'print("Verified prebuilt matplotlib cache and regular/bold SandboxFont resolution.")' \
    | MPLBACKEND=Agg MPLCONFIGDIR="${SANDBOX_MPL_PREBUILT_DIR}" python - && \
    chmod -R a+rX "${SANDBOX_MPL_PREBUILT_DIR}"

WORKDIR /app

# Copy ephemerides as an independent read-only layer (owned by root)
COPY --from=ephemeris_downloader /ephemeris/de440.bsp /ephemeris/de421.bsp /app/

# Copy application code (owned by root so sandboxuser cannot modify server/runner code)
COPY app/ /app/
RUN chmod -R a+rX /app

# Switch to the non-root user
USER sandboxuser

EXPOSE 8000

# Set PYTHONPATH
ENV PYTHONPATH=/app

# Check that the application is ready
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 CMD ["python", "-c", "import urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=3).status == 200 else 1)"]

# Start FastAPI application
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
