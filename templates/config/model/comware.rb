# 覆盖内置 Comware 模型的 prompt 判断，其余逻辑全部继承内置实现。
#
# 为什么需要：设备 sysname 里带 # @ : 之类字符时，内置正则 /^\0*(<[\w.-]+>).?$/
# 只认 字母数字_.- ，匹配不上就会报 PromptUndetect，采集一直失败。
#
# 这里把「尖括号里允许任意字符（不超过 64 个）」作为判断条件，
# 仍然要求整行就是 <...> 这一种形状，避免把配置输出里的普通文本误判成提示符。
require 'oxidized/model/comware'

class Comware
  prompt /^\0*(<[^<>\[\r\n]{1,64}>)[\s\a]?$/
end
