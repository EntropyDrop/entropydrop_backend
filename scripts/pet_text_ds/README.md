# DS 文字生成像素宠物

文字入口默认关闭。DS 的 `pet-text-worker` 将用户选择的猫或狗与描述直接交给本机 `qwen4-35b`（Qwen4-35B-A3B NVFP4），再按工坊 v1 规范校验造型。与照片服务共用 Qwen4 推理端点，各有独立消费者。文字任务仅返回造型，不生成或保存中间图。Z-Image 和 Klein 4B 只用于皮肤，皮肤服务可以独立启停。

## 仅本机预览

使用 DS 的普通用户。先确认 `qwen4-35b` 正常。检查和预览不读取生产凭据，不创建订单。避免重启已有照片服务。

```bash
cd ~/llms/pet-text-stage
V=~/llms/pet-photo-prod/.venv/bin/python
sha256sum -c release.sha256
"$V" -B launch_text.py --check
printf '%s\n' '蓝眼布偶猫，脸上白色倒V，咖啡色耳朵和尾巴，四爪白色' | "$V" -B preview.py cat --out samples/preview-cat
```

每次选择新目录。预览等待照片请求空闲，仅输出可在工坊打开的 `pet.json` 和含物种、模型、推理用时的 `report.json`。用合成描述检查异瞳、彩色领结和多宠拒绝。避免与生产流量同时批量预览。

## 重新部署到待命目录

只在文字队列和结算均已排空、文字 worker 已停、激活文件已移除后执行。以下命令在后端仓库根目录使用 Bash 执行，`DS_HOST` 为运维已有的 SSH 目标。打包限于列出的代码和设计规范。

```bash
set -euo pipefail
: "${DS_HOST:?Set DS_HOST to the DS SSH target}"
stage=$(ssh "$DS_HOST" 'umask 077; mktemp -d "$HOME/llms/.pet-text-XXXXXXXX"')
test -n "$stage"
COPYFILE_DISABLE=1 tar cf - pet_text_worker.py pet_inference/{__init__,appearance,regions,text}.py \
  pet_inference/presets.json data/pet-v1.json \
  -C scripts/pet_text_ds launch_text.py preview.py pet-text-worker.service |
  ssh "$DS_HOST" "umask 077; tar xf - -C '$stage'"
ssh "$DS_HOST" bash -s -- "$stage" <<'CHECK'
set -euo pipefail
umask 077
L=$HOME/llms/pet-photo-prod
P=$HOME/llms/pet-text-stage
cd "$1"
mkdir run
for file in pet_inference/{__init__,appearance,regions}.py pet_inference/presets.json data/pet-v1.json; do
  cmp "$L/current/$file" "$file"
done
sha256sum launch_text.py pet_text_worker.py preview.py pet-text-worker.service \
  pet_inference/{__init__,appearance,regions}.py pet_inference/presets.json \
  data/pet-v1.json pet_inference/text.py > release.sha256
sha256sum -c release.sha256
"$L/.venv/bin/python" -B launch_text.py --check
systemd-analyze --user verify "$PWD/pet-text-worker.service"
test ! -e "$P/run/worker.env"
if systemctl --user is-active --quiet pet-text-worker; then exit 1; fi
if test -e "$P"; then
  previous=$(mktemp -d "$HOME/llms/.previous-pet-text-XXXXXXXX")
  mv "$P" "$previous/pet-text-stage"
  echo "Previous release in $previous"
fi
mv "$PWD" "$P"
cd "$P"
install -m 600 -D pet-text-worker.service ~/.config/systemd/user/pet-text-worker.service
systemctl --user daemon-reload
sha256sum release.sha256
CHECK
```

保留上一目录及其样例。若版本检查不通过，先核对照片服务的配置版本，再决定更新哪个部署。不要覆盖既有照片服务、复制凭据或连接主 Redis。

## 正式开放

1. 确认备份、当前迁移版本、前端和账号服务版本。保持 `PET_TEXT_ENABLED=false` 与 `PET_PHOTO_ENABLED=true`。先依次迁移账号库 `9ac0b43d7e61` → `ebd4c1a79302` → `ced7b691ce05` → `2ac416ce75b0`。即使入口关闭，仍会读取 `text_species`、`retain_generation_details`、历史 `pet_reference_images.prompt` 和独立的 `pet_text_prompts`。先发布兼容两种任务的后台结算进程，再更新 API 和 `VITE_PET_PHOTO_ENABLED=true` 的前端。`SKIN_Q8_ENABLED` 与文字宠物独立。
2. 核对 `pet-photo-prod-link`、`qwen4-35b` 及本机预览。专用 Redis 通过 DS 上的 `127.0.0.1:26382` 隧道访问，要求 `save=""`、`appendonly=no` 和 Redis 7+。激活后 `launch_text.py` 复用现有照片启动脚本的凭据校验和连接方式。确认 `queue_text_to_pet` 与 `high_queue_text_to_pet` 没有旧任务或其他消费者。
3. 仅在正式开放时于 DS 执行以下命令。用户单元没有开机自启。核对两条队列上同一名消费者的心跳和日志。活动测试期间只向已核准的测试账号提交合成描述。

```bash
cd ~/llms/pet-text-stage
umask 077
printf '%s\n' 'PET_TEXT_WORKER_ENABLED=1' > run/worker.env
systemctl --user start pet-text-worker
systemctl --user is-active pet-text-worker
```

4. 最后将 API 的 `PET_TEXT_ENABLED` 设为 `true`。登录后历史接口 `GET /api/pets/photo-jobs` 返回 `text_enabled=true`，`GET /api/pets/photo-jobs/queue-status?mode=text` 应可读。打开 `/pet/generate` 核验免费公开、Pro 私密、刷新续查、原位编辑、历史记录、扣费和失败退款。从生成结果及历史打开原作详情，核对提示词和公开提示，确认文字详情页没有图片占位、缩略图请求或放大入口。访客可看公开原作，私密原作对访客返回 404。文字作品的 `/reference` 对所有人返回 404，照片作品仍可按权限查看原图。再检查一条无效描述重复提交和轮询后只退一次 5 积分。旧客户端未传 `retain_generation_details=true` 时只生成作品。确认管理员监控显示独立队列，观察同时有皮肤和照片任务时的等待时间。见[接口与离线测试](../../docs/pets.md#text-generation)。

## 回退

先将 API 的 `PET_TEXT_ENABLED` 设为 `false`，保留兼容的结算进程、`PET_PHOTO_ENABLED=true` 和 Redis。核对两条文字队列、在途任务和 `pet_photo_jobs` 中 `text_species IS NOT NULL` 的未结回执都已排空。停止 `pet-text-worker`，移除其目录下的 `run/worker.env`。需要回退工作进程文件时，保留当前目录，恢复旧目录和对应的用户单元后执行 `systemctl --user daemon-reload`。保留回执、公开许可、作品和迁移。已保存的文字资料和在途任务受迁移降级保护。不要清空 Redis 或中断照片服务。旧版依赖已移除的皮肤服务宠物接口，不能直接启动旧版工作进程。回退优先保持文字入口关闭，恢复兼容版本并验证后再启用。
