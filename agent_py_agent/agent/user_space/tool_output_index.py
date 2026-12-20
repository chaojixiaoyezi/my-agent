"""工具索引的运行目录来源。按原件优先顺序读，路径发现和逐行解析共用同一打包域。"""
from functools import partial

from ..common import tool_index_stream, tool_output_paths
from . import packed_run_tool_output_index_paths, read_packed_run_file


def historical_tool_output_index_paths(root):
    loose = tool_output_paths.historical_tool_output_index_paths(root)
    return loose.with_packed(packed_run_tool_output_index_paths)


tool_output_index_paths_for_lookup = partial(
    tool_output_paths.tool_output_index_paths_for_lookup, discover_history=historical_tool_output_index_paths,
)
iter_prescreened_tool_index_lines = partial(
    tool_index_stream.iter_prescreened_tool_index_lines, read_missing=read_packed_run_file,
)
iter_decoded_tool_index_objects = partial(
    tool_index_stream.iter_decoded_tool_index_objects, read_missing=read_packed_run_file,
)
