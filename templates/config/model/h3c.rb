# 覆盖内置 H3C 模型的 prompt 判断，其余逻辑继承内置实现。
#
# 你是被这一条卡住的：设备提示符是 <SH-AP-G#3FL2-01-ASW-01>，
# 内置正则 ^[<\[][\w.-]+[>\]]$ 不认 # ，直接 PromptUndetect。
#
# 新版允许方括号 / 尖括号里出现任意字符（≤64 个，不含括号和换行）。
require 'oxidized/model/h3c'

class H3C
  prompt /^[<\[][^<>\[\]\r\n]{1,64}[>\]]$/
end
