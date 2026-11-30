# -*- coding: utf-8 -*-
"""
routes/factor/mining/ -- 因子挖掘子路由包

RL / SVD / ML 各挖掘路由已拆分到本包:
common.py(mining/status 公共入口) / rl.py / svd.py / ml.py。
(原 GP / LLM-GP / QuantGP 三条 GP 系挖掘路线已下线删除, 因子挖掘收口为 RL 方案。)
routes/factor_rl.py 仅作兼容入口, 实现在 mining/rl.py。
"""
