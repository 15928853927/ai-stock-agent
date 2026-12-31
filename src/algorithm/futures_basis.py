"""
futures_basis.py — 期指基差层
优先调用 futures_fetch 取 IC/IM 实时年化基差率; 实时源失败/为空则回退
data/input/sample_basis.json。根据年化贴水率给出 suggested_contract。
输出结构不变: 含 layer / basis_source / target_weight / current_weight / suggested_contract。
  - basis_source="realtime_tencent"   : 实时源命中(腾讯主源)
  - basis_source="realtime_sina"      : 实时源命中(新浪备用源)
  - basis_source="realtime_akshare"  : 实时源命中(akshare备用源)
  - basis_source="fallback_sample"  : 实时源失败, 回退 sample_basis.json
独立运行: python src/algorithm/futures_basis.py
"""
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR))

from src.algorithm import futures_fetch


def load_rules() -> dict:
    with open(BASE_DIR / "config" / "rules.json", "r", encoding="utf-8") as f:
        return json.load(f)


def decide_contract(basis_pct: float, high_th: float, low_th: float) -> str:
    """basis_pct 为年化贴水率(正=贴水)"""
    if basis_pct > high_th:
        return "远月合约(贴水较深, 远月吃贴水)"
    if basis_pct < low_th:
        return "近月合约(贴水较浅, 近月换月)"
    return "当前主力合约(贴水适中)"


def run(input_path: str = None, output_path: str = None) -> dict:
    rules = load_rules()

    # 1) 优先取实时基差; 任一品种缺失即视为实时源失败
    live = None
    try:
        live = futures_fetch.fetch_basis()
    except Exception as e:
        print(f"[futures_basis] 实时基差取数异常: {e}")
        live = None

    if live and live.get("IC_annualized") is not None and live.get("IM_annualized") is not None:
        ic = float(live["IC_annualized"])
        im = float(live["IM_annualized"])
        # basis_source 精确标注实时来源: realtime_tencent / realtime_sina / realtime_akshare
        src = live.get("source", "tencent")
        basis_source = f"realtime_{src}" if src in ("tencent", "sina", "akshare") else "realtime_tencent"
    else:
        # 2) 回退 sample_basis.json
        if input_path is None:
            input_path = BASE_DIR / "data" / "input" / "sample_basis.json"
        else:
            input_path = Path(input_path)
        with open(input_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        ic = data.get("IC_annualized_discount", 0.0)
        im = data.get("IM_annualized_discount", 0.0)
        basis_source = "fallback_sample"

    fr = rules["futures_basis"]
    ic_contract = decide_contract(
        ic, fr["IC_discount_annualized_threshold_high"], fr["IC_discount_annualized_threshold_low"]
    )
    im_contract = decide_contract(
        im, fr["IM_discount_annualized_threshold_high"], fr["IM_discount_annualized_threshold_low"]
    )

    target_weight = fr["layer_weight_cap"]
    try:
        from src import portfolio_tracker
        current_weight = portfolio_tracker.get_current_weights(rules).get("futures", target_weight)
    except Exception:
        current_weight = target_weight

    result = {
        "layer": "futures_basis",
        "IC_annualized": ic,
        "IM_annualized": im,
        "basis_source": basis_source,
        "suggested_contract": {
            "IC": ic_contract,
            "IM": im_contract,
        },
        "target_weight": target_weight,
        "current_weight": current_weight,
        # 近月合约明细(合约代码/期货价/现货价/到期日), 仅供影子组合跟踪与审计, 不参与裁决
        "contract_detail": (live.get("detail") or {}) if live else {},
    }

    if output_path is None:
        output_path = BASE_DIR / "data" / "output" / "futures_basis_result.json"
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    return result


if __name__ == "__main__":
    res = run()
    print(json.dumps(res, ensure_ascii=False, indent=2))
