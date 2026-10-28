"""积分流水的用途名称：面试准备与学习计划必须能准确显示。"""


def test_operation_names_cover_interview_and_learning_plan():
    from career_ui.credits import operation_name

    assert operation_name("/api/interview") == "面试准备"
    assert operation_name("/api/learning-plan") == "学习计划"
    assert operation_name("/api/match") == "岗位匹配"
    assert operation_name("knowledge_index") == "文件索引"
    assert operation_name("/api/unknown-path") == "模型处理"
    assert operation_name(None) == "—"
