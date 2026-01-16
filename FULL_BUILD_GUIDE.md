#!/usr/bin/env bash
set -euo pipefail


# Repo context
# Run this from the root of the opensearch-build repo (the one that has ./src/run_build.py)
# Example:
#   cd ~/repos/opensearch-build


# System deps (Ubuntu)

sudo apt-get update
sudo apt-get install -y \
  cmake build-essential pkg-config \
  libopenblas-dev liblapack-dev \
  gcc-10 g++-10 gfortran-10 \
  openjdk-21-jdk \
  python3-venv python3-pip


# Java 21 env (current shell)

export JAVA_HOME=/usr/lib/jvm/java-21-openjdk-amd64
export PATH="$JAVA_HOME/bin:$PATH"
java -version

# Persist Gradle Java home
mkdir -p ~/.gradle
if ! grep -q '^org.gradle.java.home=' ~/.gradle/gradle.properties 2>/dev/null; then
  echo "org.gradle.java.home=/usr/lib/jvm/java-21-openjdk-amd64" >> ~/.gradle/gradle.properties
fi


# GCC-10 wrapper commands 
# IMPORTANT: wrappers must call gcc-10 / g++-10 / gfortran-10 (not default gcc)

sudo tee /usr/local/bin/gcc10-gcc >/dev/null <<'EOF'
#!/usr/bin/env bash
exec gcc-10 "$@"
EOF

sudo tee /usr/local/bin/gcc10-g++ >/dev/null <<'EOF'
#!/usr/bin/env bash
exec g++-10 "$@"
EOF

sudo tee /usr/local/bin/gcc10-gfortran >/dev/null <<'EOF'
#!/usr/bin/env bash
exec gfortran-10 "$@"
EOF

sudo chmod +x /usr/local/bin/gcc10-gcc /usr/local/bin/gcc10-g++ /usr/local/bin/gcc10-gfortran
export PATH="/usr/local/bin:$PATH"

# Sanity checks
gcc10-gcc --version | head -n 1
gcc-10 --version | head -n 1
gfortran-10 --version | head -n 1


# Python venv + install opensearch-build deps

python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -U pip setuptools wheel

# opensearch-build uses pyproject.toml:
python3 -m pip install -e .


# Gradle cache warmup settings
# This is the important part: keep GRADLE_USER_HOME stable between runs.
export OPENSEARCH_BUILD_GRADLE_WARMUP=1
export GRADLE_USER_HOME="${HOME}/.gradle-opensearch-build-cache"
mkdir -p "$GRADLE_USER_HOME"

export GRADLE_MAX_WORKERS=1
export GRADLE_JVMARGS="-Xms256m -Xmx2g"


# Build (online)
python3 ./src/run_build.py manifests/3.0.0/opensearch-3.0.0.yml


# Offline validation (same cache)
export GRADLE_OFFLINE=1
python3 ./src/run_build.py manifests/3.0.0/opensearch-3.0.0.yml
