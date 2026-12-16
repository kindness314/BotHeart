"""本地计算 QQ 密码的 MD5（供 NapCat 快速登录免扫码用）。

用法：在项目根目录运行
    python scripts/qq_md5.py
输入 QQ 密码（输入时不回显），脚本输出 32 位小写 MD5。
密码不会写入任何文件、不会出现此脚本之外的地方。
"""
import hashlib
import getpass

pwd = getpass.getpass("请输入 QQ 密码（输入时不显示）：")
if not pwd:
    print("未输入，退出")
    raise SystemExit(1)
digest = hashlib.md5(pwd.encode("utf-8")).hexdigest()
print("NAPCAT_QUICK_PASSWORD_MD5=" + digest)
print("（请仅自行写入本机私密 .env 文件，切勿通过聊天发送给他人或粘贴到公开位置）")
