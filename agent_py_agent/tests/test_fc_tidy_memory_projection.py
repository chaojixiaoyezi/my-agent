from agent_py_agent.agent.conversation.history_seed import ProjectedHistoryRows


def test_opened_memory_rows_keep_source_and_projection():
    rows = ("first", "second")

    def project_row(row, *, current_epoch):
        return row, current_epoch

    source = ProjectedHistoryRows(rows, project_row, current_epoch=3.0)
    with source.opened() as projected:
        assert projected.rows is rows
        assert list(projected) == [("first", 3.0), ("second", 3.0)]
        assert projected[1] == ("second", 3.0)
