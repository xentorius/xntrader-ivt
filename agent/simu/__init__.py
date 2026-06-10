"""Module simu — virtual exit watcher pour trades mode='simu'.

Les stratégies en force_simu (XN_STRATEGY_FORCE_SIMU) ne placent pas d'ordre
Ouinex. Sans watcher, les trades restent OPEN indéfiniment et le rapport A/B
ne peut pas calculer les P&L. Ce module les ferme virtuellement quand le
prix touche SL ou TP1.
"""
