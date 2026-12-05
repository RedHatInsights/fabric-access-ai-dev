#!/bin/bash
set -e

echo "fabric-access-ai-dev" > /home/botuser/app/.instance-id

# Hermetic Konflux builds: this repository's rpms.lock.yaml,
# artifacts.lock.yaml and requirements.txt feed the cachi2 prefetch
# ({"type":"rpm","path":"."}, {"type":"generic","path":"."} and
# {"type":"pip","path":"."} prefetch entries). The dnf commands below then
# resolve offline from the local hermeto repos, which keep the ubi-* repo
# ids. Non-hermetic and local builds keep the network paths. Dockerfile.runner
# sources /cachi2/cachi2.env before this script runs.
hermetic_artifact() {
    local f="/cachi2/output/deps/generic/$1"
    [ -f "$f" ] && echo "$f"
}

# Bake in Redis and PostgreSQL for on-demand startup, not at image build or boot.
# Keep libpq-devel for psycopg2; nss_wrapper supports initdb under unmapped UIDs.
ubi_dnf=(dnf --disableplugin=subscription-manager --disablerepo='*' --enablerepo='ubi-*')
"${ubi_dnf[@]}" -y module enable redis:7
"${ubi_dnf[@]}" -y --nodocs --setopt=install_weak_deps=False install \
    redis nss_wrapper libpq-devel openssl-devel libicu-devel zlib-devel \
    gcc make pkgconf-pkg-config tar gzip
"${ubi_dnf[@]}" clean all

# UBI does not publish a PostgreSQL 16 server RPM. Verify the upstream release
# archive before building the server and clients into an isolated prefix.
(
    pg_version=16.16
    pg_sha256=3e930f3366f675ab26e873d16201201f8e9b6d9bc13686e4465380271145ea2d
    pg_archive="postgresql-$pg_version.tar.gz"
    # Keep the prefix inside /usr/local: the sandbox filesystem policy grants
    # execute under /usr (the gateway baseline), while /opt outside /opt/rehor
    # and /opt/opencode is denied. /usr/local/bin symlinks into /opt/rbac-postgres
    # therefore failed with EACCES under the OpenShell Landlock supervisor.
    pg_prefix=/usr/local/rbac-postgres
    build_dir=$(mktemp -d)
    trap 'rm -rf -- "$build_dir"' EXIT
    cd "$build_dir"
    # Hermetic builds take the checksummed copy from the cachi2 prefetch
    # (artifacts.lock.yaml); the sha256 check below still applies to it.
    if [ -n "$(hermetic_artifact "$pg_archive")" ]; then
        cp "$(hermetic_artifact "$pg_archive")" "$pg_archive"
    else
        curl --fail --silent --show-error --location --retry 3 \
            --proto '=https' --proto-redir '=https' --output "$pg_archive" \
            "https://ftp.postgresql.org/pub/source/v$pg_version/$pg_archive"
    fi
    printf '%s  %s\n' "$pg_sha256" "$pg_archive" | sha256sum --check --strict
    tar -xzf "$pg_archive"
    cd "postgresql-$pg_version"
    # UBI does not ship readline-devel; psql still supports noninteractive use.
    ./configure --prefix="$pg_prefix" --with-openssl --without-readline
    make -j"$(nproc)"
    make install
    # insights-rbac migration management.0084 enables pg_trgm for GIN indexes.
    make -C contrib/pg_trgm -j"$(nproc)"
    make -C contrib/pg_trgm install
    for bin in postgres initdb pg_ctl pg_isready psql pg_dump pg_dumpall pg_restore createdb dropdb createuser dropuser; do
        ln -sfn "$pg_prefix/bin/$bin" "/usr/local/bin/$bin"
    done
)

# pipenv — RBAC project uses pipenv for virtualenv and dependency management.
# Hermetic builds resolve it (and its dependencies) from this repository's
# requirements.txt via the cachi2 pip index.
pip3.12 install --no-cache-dir pipenv

# entitlements-api-go requires Go 1.26.5; the goenv preset already installs
# newer toolchains (GOVERSIONS), so only download 1.26.5 when nothing
# satisfying it is present — never under hermetic builds, where goenv would
# need the network.
export GOENV_ROOT="${GOENV_ROOT:-/usr/local/goenv}"
export PATH="$GOENV_ROOT/bin:$PATH"
eval "$(goenv init -)"
if ! goenv versions --bare 2>/dev/null | grep -qE '^1\.26\.([5-9]|[1-9][0-9])$'; then
    goenv install 1.26.5
fi

echo "Instance setup complete: fabric-access-ai-dev"
