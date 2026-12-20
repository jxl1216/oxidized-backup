# 覆盖内置华为 VRP 模型的 prompt 判断。
#
# 华为设备的提示符形如 <SW-CORE-01>，内置正则 /^.*(<[\w.-]+>)$/ 同样只认
# 字母数字_.- ；sysname 里带 # @ : 之类字符就会采集失败。
#
# 这里放宽为「尖括号里允许任意字符（≤64 个）」。
require 'oxidized/model/vrp'

class VRP
  prompt /^.*(<[^<>\[\]\r\n]{1,64}>)$/
end
