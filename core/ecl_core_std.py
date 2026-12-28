"""ECL 计算内核（纯 Python 标准库版，可直接嵌入 Coze / 任意低代码平台代码节点）。
不依赖 numpy/pandas，不联网、不读公司自披露答案。
"""
import math


def solve_linear(A, b):
    """高斯消元解线性方程组 A x = b（带主元选择）。"""
    n = len(A)
    M = [list(map(float, A[i])) + [float(b[i])] for i in range(n)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            continue
        M[col], M[piv] = M[piv], M[col]
        for r in range(n):
            if r == col:
                continue
            factor = M[r][col] / M[col][col] if abs(M[col][col]) > 1e-12 else 0.0
            for c in range(col, n + 1):
                M[r][c] -= factor * M[col][c]
    x = [0.0] * n
    for i in range(n):
        if abs(M[i][i]) > 1e-12:
            x[i] = M[i][n] / M[i][i]
    return x


def inverse_mat(A):
    """求矩阵逆（高斯-约当法）。"""
    n = len(A)
    M = [list(map(float, A[i])) + [1.0 if j == i else 0.0 for j in range(n)] for i in range(n)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            continue
        M[col], M[piv] = M[piv], M[col]
        div = M[col][col]
        M[col] = [v / div for v in M[col]]
        for r in range(n):
            if r != col:
                f = M[r][col]
                M[r] = [M[r][c] - f * M[col][c] for c in range(2 * n)]
    return [row[n:] for row in M]


def ols(y, X, names=None):
    """最小二乘：返回 beta / se / t / r2 / n / df。"""
    n = len(y)
    k = len(X[0])
    xt_x = [[sum(X[r][i] * X[r][j] for r in range(n)) for j in range(k)] for i in range(k)]
    xt_y = [sum(X[r][i] * y[r] for r in range(n)) for i in range(k)]
    inv = inverse_mat(xt_x)
    beta = [sum(inv[i][j] * xt_y[j] for j in range(k)) for i in range(k)]
    ybar = sum(y) / n
    sst = sum((yi - ybar) ** 2 for yi in y)
    sse = sum((y[r] - sum(X[r][i] * beta[i] for i in range(k))) ** 2 for r in range(n))
    df = n - k
    s2 = sse / df if df > 0 else float('nan')
    se = [math.sqrt(max(0.0, inv[i][i] * s2)) if df > 0 else float('nan') for i in range(k)]
    t = [(beta[i] / se[i] if se[i] > 0 else float('nan')) for i in range(k)]
    r2 = (1.0 - sse / sst) if sst > 1e-12 else float('nan')
    return {'beta': beta, 'se': se, 't': t, 'r2': r2, 'n': n, 'df': df,
            'names': names or ['x%d' % i for i in range(k)]}


def median(vals):
    s = sorted(v for v in vals if v is not None)
    n = len(s)
    if n == 0:
        return None
    return s[n // 2] if n % 2 == 1 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def compute_loss_rates(m, q_last=1.0):
    """滚动迁徙率连乘：h_5 = q_last，h_i = m_i × h_{i+1}。"""
    h = [0.0] * 6
    h[5] = q_last
    for i in range(4, -1, -1):
        h[i] = m[i] * h[i + 1]
    return h


def project_ecl_ledger(projects, macro_shock=0.0):
    """项目级本地 ECL 计算：对项目台账逐笔计算 PD×LGD×EAD 后汇总。
    projects: [{'project_id','outstanding_wan','aging_bucket'(0..5),'collateral_cov'(0..1)}]
    macro_shock: 前瞻景气冲击系数（正数=经济恶化，放大 PD）。
    """
    details = []
    total_ead = 0.0
    total_ecl = 0.0
    for p in projects:
        ead = float(p['outstanding_wan'])
        bucket = max(0, min(5, int(p['aging_bucket'])))
        base_pd = [0.015, 0.06, 0.18, 0.38, 0.65, 0.95][bucket]
        # 前瞻调整 PD（逻辑斯蒂平滑放大），并截断在 [0.01, 0.99]
        pd_adj = min(0.99, max(0.01, base_pd * (1.0 + 1.5 * macro_shock)))
        cov = min(1.0, max(0.0, float(p.get('collateral_cov', 0.0))))
        lgd = min(0.95, max(0.2, 0.85 - 0.55 * cov))  # 抵押越足，违约损失率 LGD 越低
        ecl = ead * pd_adj * lgd
        details.append({'project_id': p['project_id'], 'ead_wan': round(ead, 2),
                        'pd': round(pd_adj, 4), 'lgd': round(lgd, 4),
                        'ecl_wan': round(ecl, 4)})
        total_ead += ead
        total_ecl += ecl
    details.sort(key=lambda d: d['ecl_wan'], reverse=True)
    return {
        'project_count': len(projects),
        'total_exposure_wan': round(total_ead, 2),
        'total_ecl_wan': round(total_ecl, 2),
        'implied_ecl_rate': round(total_ecl / total_ead, 6) if total_ead else 0.0,
        'top_risk_projects': details[:10],
    }
