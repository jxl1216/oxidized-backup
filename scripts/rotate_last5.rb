#!/usr/bin/env ruby
# post_store 归档钩子（可配置保留策略版）
# 保留策略读自 /home/oxidized/.config/oxidized/system_config.json 的 archive 段：
#   keep_count : 每台设备保留几份（current + v1..vN，默认 6）
#   keep_days  : 0=不限；>0 时删除 mtime 超过该天数的 .cfg.gz
#   cleanup_on_hook : 每次 post_store 是否顺带清理（后台线程另有定时清理兜底）
require "open3"
require "zlib"
require "json"
require "fileutils"

repo = "/home/oxidized/.config/oxidized/configs.git"
cfg_path = "/home/oxidized/.config/oxidized/system_config.json"
name = ENV.fetch("OX_NODE_NAME")
ref  = ENV.fetch("OX_REPO_COMMITREF")

cfg = {}
begin
  cfg = JSON.parse(File.read(cfg_path)).fetch("archive", {})
rescue StandardError
  cfg = {}
end
keep_count = [[cfg.fetch("keep_count", 6).to_i, 1].max, 50].min
keep_days  = cfg.fetch("keep_days", 0).to_i
cleanup    = cfg.fetch("cleanup_on_hook", true) != false

out = "/srv/config-archive/#{name}"
FileUtils.mkdir_p(out)

files, = Open3.capture2("git", "-c", "safe.directory=#{repo}", "-C", repo,
                        "show", "--pretty=format:", "--name-only", ref)
path = files.split.reject(&:empty?).first
data, = Open3.capture2("git", "-c", "safe.directory=#{repo}", "-C", repo,
                       "show", "#{ref}:#{path}")

# 轮转：v(n-2) -> v(n-1) ... v1 -> v2，current -> v1
# 最终共 keep_count 份：current + v1..v(keep_count-1)
(keep_count - 2).downto(1) do |i|
  src = "#{out}/v#{i}.cfg.gz"
  FileUtils.mv(src, "#{out}/v#{i + 1}.cfg.gz") if File.exist?(src)
end
cur = "#{out}/current.cfg.gz"
FileUtils.mv(cur, "#{out}/v1.cfg.gz") if File.exist?(cur) && keep_count > 1
Zlib::GzipWriter.open(cur) { |gz| gz.write(data) }

if cleanup
  cutoff = keep_days > 0 ? (Time.now - keep_days * 86400) : nil
  Dir.glob("#{out}/*.cfg.gz").sort_by { |p| File.mtime(p) }.reverse.each_with_index do |p, idx|
    too_many = idx >= keep_count
    too_old  = cutoff && File.mtime(p) < cutoff
    is_latest = File.basename(p) == "current.cfg.gz"
    next if is_latest && idx == 0 && !too_old
    FileUtils.rm_f(p) if too_many || too_old
  end
end
