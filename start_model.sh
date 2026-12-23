#!/usr/bin/env bash
# 赛题一部署说明要求根目录 start_model.sh：转发 deploy/start_model.sh（parser写死+探针门）
set -u
cd "$(dirname "$0")"
exec ./deploy/start_model.sh "$@"
