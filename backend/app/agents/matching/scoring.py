"""Fixed, bounded score arithmetic and display thresholds."""
from app.core.schemas import MatchEvaluation


def calculate_total_score(evaluation: MatchEvaluation) -> float:
    """使用固定权重计算岗位匹配总分。"""
    scores = evaluation.scores
    total = (
            scores.skill * 0.40
            + scores.experience * 0.25
            + scores.responsibility * 0.20
            + scores.education * 0.10
            + scores.bonus * 0.05
    )
    return round(min(100.0, max(0.0, total)), 2)


def get_match_level(score: float) -> str:
    """根据总分返回中文匹配等级。"""
    if score >= 85:
        return "高度匹配"
    if score >= 70:
        return "较为匹配"
    if score >= 55:
        return "一般匹配"
    if score >= 40:
        return "匹配度较低"
    return "暂不匹配"


