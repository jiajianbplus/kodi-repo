# -*- coding: utf-8 -*-
"""影院版本地验签桩（原版为 Ed25519 验签，失败即未授权）。"""
def check():
    return True, "cinema"
def ok():
    return True
def _check_original():
    return True, "cinema"
