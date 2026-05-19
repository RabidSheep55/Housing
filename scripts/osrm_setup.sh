#!/usr/bin/env bash
# One-time OSRM preprocessing for foot and bike profiles over Greater London.
#
# Run from project root:
#     ./scripts/osrm_setup.sh
#
# Produces:
#     osrm/foot/greater-london-latest.osrm*     (foot graph)
#     osrm/bike/greater-london-latest.osrm*     (bike graph)
#
# After this completes, `docker compose up -d` will start both routers.
#
# Total: ~250 MB download + ~10 minutes preprocessing + ~2 GB on disk.

set -euo pipefail

PBF_URL="https://download.geofabrik.de/europe/united-kingdom/england/greater-london-latest.osm.pbf"
PBF_NAME="greater-london-latest.osm.pbf"
OSRM_IMAGE="ghcr.io/project-osrm/osrm-backend:latest"
# OSRM only publishes amd64. On Apple Silicon Docker runs it via Rosetta.
PLATFORM="linux/amd64"

cd "$(dirname "$0")/.."  # project root
mkdir -p osrm/foot osrm/bike

echo "==> Pulling OSRM Docker image ($PLATFORM)"
docker pull --platform "$PLATFORM" "$OSRM_IMAGE"

if [[ ! -f "osrm/$PBF_NAME" ]]; then
    echo "==> Downloading $PBF_NAME"
    curl -L -o "osrm/$PBF_NAME" "$PBF_URL"
else
    echo "==> $PBF_NAME already present (skip download)"
fi

preprocess_profile () {
    local profile_lua="$1"        # foot.lua or bicycle.lua (Lua profile in the image)
    local target_dir="$2"         # osrm/foot or osrm/bike
    local label="$3"              # 'foot' / 'bike' for log messages

    echo "==> [$label] Copying PBF into $target_dir"
    cp -f "osrm/$PBF_NAME" "$target_dir/$PBF_NAME"

    echo "==> [$label] osrm-extract ($profile_lua)"
    docker run --rm -t --platform "$PLATFORM" \
        -v "$(pwd)/$target_dir:/data" "$OSRM_IMAGE" \
        osrm-extract -p "/opt/$profile_lua" "/data/$PBF_NAME"

    echo "==> [$label] osrm-partition"
    docker run --rm -t --platform "$PLATFORM" \
        -v "$(pwd)/$target_dir:/data" "$OSRM_IMAGE" \
        osrm-partition "/data/greater-london-latest.osrm"

    echo "==> [$label] osrm-customize"
    docker run --rm -t --platform "$PLATFORM" \
        -v "$(pwd)/$target_dir:/data" "$OSRM_IMAGE" \
        osrm-customize "/data/greater-london-latest.osrm"

    # The original .pbf is no longer needed for routing — delete to save ~250 MB.
    rm -f "$target_dir/$PBF_NAME"
    echo "==> [$label] done"
}

preprocess_profile foot.lua osrm/foot foot
preprocess_profile bicycle.lua osrm/bike bike

echo
echo "==> Preprocessing complete."
echo "Start the routers:"
echo "    docker compose up -d"
echo
echo "Then in config.yaml set:"
echo "    osrm:"
echo "      walking_url: \"http://localhost:5001\""
echo "      cycling_url: \"http://localhost:5002\""
