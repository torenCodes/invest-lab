#!/usr/bin/env bash
# Assembles the public site into Website/dist. Render runs this on every deploy.
# Each dashboard folder is published under its short web address.
set -euo pipefail
cd "$(dirname "$0")"

rm -rf dist
mkdir -p dist/images
cp index.html blog.html styles.css robots.txt sitemap.xml dist/
cp -r Blog dist/Blog
cp images/*.jpg images/*.png dist/images/

dashboard() {                       # dashboard <folder> <web address>
  mkdir -p "dist/$2/data"
  cp "$1/index.html" "dist/$2/"
  cp "$1"/data/*.json "dist/$2/data/"
}
dashboard MarketDashboard movers-shakers
dashboard TheMarathon     marathon
dashboard InsiderBuying   insider-buying
dashboard PatternScanner  patterns
dashboard TheAnalyst      analyst

echo "Built $(find dist -type f | wc -l) files, $(du -sh dist | cut -f1)"
