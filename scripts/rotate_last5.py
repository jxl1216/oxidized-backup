import os, subprocess, gzip, shutil

repo = "/home/oxidized/.config/oxidized/configs.git"
name = os.environ["OX_NODE_NAME"]
ref = os.environ["OX_REPO_COMMITREF"]
# Oxidized 在 post_store 事件里传入设备名和本次提交号

out = "/srv/config-archive/" + name
os.makedirs(out, exist_ok=True)
# 为该设备建归档目录

files = subprocess.check_output(
    ["git", "-C", repo, "show", "--pretty=format:", "--name-only", ref],
    text=True).split()
# 查出本次提交改了哪个文件

path = next(f for f in files if f.strip())
data = subprocess.check_output(["git", "-C", repo, "show", f"{ref}:{path}"])
# 读出本次配置内容

for i in range(4, 0, -1):
    src, dst = f"{out}/v{i}.cfg.gz", f"{out}/v{i+1}.cfg.gz"
    if os.path.exists(src):
        shutil.move(src, dst)
    # 把 v4→v5、v3→v4……依次后移，最旧的自动被覆盖

if os.path.exists(f"{out}/current.cfg.gz"):
    shutil.move(f"{out}/current.cfg.gz", f"{out}/v1.cfg.gz")
    # 旧的 current 变成 v1
with gzip.open(f"{out}/current.cfg.gz", "wb") as f:
    f.write(data)
    # 新配置写成 current；最终每台设备只有 current + v1~v5 共 6 个文件
