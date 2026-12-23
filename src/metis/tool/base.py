from abc import ABC, abstractmethod
from typing import Any, Dict, Optional, List, Literal, ClassVar
from pydantic import BaseModel, Field
from contextvars import ContextVar
import json
import csv
import io
from metis.logger import logger


# Context variable for agent reference - survives Pydantic instance reconstruction
_current_agent: ContextVar[Optional[Any]] = ContextVar('_current_agent', default=None)


# 标准输出schema定义 - MCP协议格式
# 注意：此schema用于描述工具返回的实际数据结构
# 如果工具没有配置output_schema，将使用此默认schema
STANDARD_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {

    },
    "required": []
}


class BaseTool(ABC, BaseModel):
    name: str
    chinese_name: str
    description: str
    parameters: Optional[dict] = None
    output_schema: Optional[dict] = Field(default_factory=lambda: STANDARD_OUTPUT_SCHEMA.copy())

    class Config:
        arbitrary_types_allowed = True

    async def __call__(self, **kwargs) -> Any:
        """
        Execute the tool with given parameters, validate the result,
        and retry if validation fails.
        
        Args:
            **kwargs: Parameters to pass to execute method
            
        Returns:
            Any: The validated result from execute method
            
        Raises:
            Exception: If maximum retries exceeded or validation consistently fails
            
        Note:
            validate_result should return {'status': True, 'msg': ''} for success,
            {'status': False, 'msg': 'error message'} for failure, or None for no validation.
            If execute or validate_result raises an exception, it will be propagated immediately.
            The 'msg' from validate_result will be passed to the next execute call as 'validation_msg'.
        """
        max_retries = 10
        retry_count = 0
        validation_feedback = {}  # 存储验证反馈
        current_kwargs = {**kwargs, **validation_feedback}

        while retry_count < max_retries:
            # Execute the tool with current parameters and validation feedback
            if 'validation_msg' in validation_feedback and 'query' in current_kwargs:
                current_kwargs['query'] += validation_feedback['validation_msg']
            result = await self.execute(**current_kwargs)
            
            # Validate the result - can return feedback for next iteration
            feedback = await self.validate_result(result=result, **current_kwargs)
            
            # If validate_result returns None or status is True, validation passed
            if feedback is None or (isinstance(feedback, dict) and feedback.get('status', True)):
                return result
            else:
                # Validation failed but provided feedback for next retry
                retry_count += 1
                
                # Extract feedback for next iteration
                if isinstance(feedback, dict):
                    error_msg = feedback.get('msg', '验证失败')
                    logger.warning(f"工具 {self.name} 验证失败，第 {retry_count}/{max_retries} 次重试: {error_msg}")
                    # Add msg to validation_feedback for next iteration
                    if 'msg' in feedback:
                        validation_feedback['validation_msg'] = "   " + feedback['msg']
                else:
                    logger.warning(f"工具 {self.name} 验证失败，第 {retry_count}/{max_retries} 次重试")
        
        # If we exited the loop without returning (max retries exceeded)
        error_msg = f"工具 {self.name} 在 {max_retries} 次重试后验证仍然失败"
        logger.error(error_msg)
        raise Exception(error_msg)

    @abstractmethod
    async def execute(self, **kwargs) -> Any:
        """Execute the tool with given parameters."""

    async def validate_result(self, result: Any = None, **kwargs) -> Optional[Dict]:
        """
        Validate the tool's execution results and provide feedback for improvement.
        
        Args:
            result: The result from execute method
            **kwargs: Additional parameters (may include 'validation_msg' from previous iteration)
            
        Returns:
            Optional[Dict]: 
                - {'status': True, 'msg': ''}: validation passed
                - {'status': False, 'msg': 'error message'}: validation failed (will be retried)
                - None: no validation performed (default)
            
        Note:
            Tools can still raise exceptions for critical failures (will propagate immediately).
            Returning a dict with feedback is preferred for iterative improvement.
            The 'msg' will be passed to the next execute call as 'validation_msg'.
        """
        # Default implementation: no validation
        return None

    def to_param(self) -> Dict:
        """Convert tool to function call format."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

class PlanToolResult:
    output: Optional[str] = ''
    def __init__(self, output: str = ''):
        self.output = output

    def __str__(self) -> str:
        return self.output if self.output else ''


class ToolStreamChunk:
    """A text chunk emitted by a tool streaming interface."""

    def __init__(
        self,
        content: str,
        result: Optional[Any] = None,
        status: Optional[str] = None,
    ):
        self.content = content
        self.result = result
        self.status = status

    def __str__(self) -> str:
        return self.content


class ToolResult(BaseModel):
    """工具调用结果统一化"""
    status: Literal["Fail", 'Success', 'Warning', 'Running'] = Field(...)
    tool_name: Optional[str] = ''
    error_msg: Optional[str] = ''
    msg: Optional[str] = ''
    responses: Optional[List[Dict[str, Any]]] = Field(default_factory=list)
    struct_rst: Optional[Dict[str, Any]] = Field(default_factory=dict)
    result: ClassVar[Optional[Dict[str, Any]]] = None  # 使用 ClassVar 标记为类变量而非字段

    def gen_llm_msg(self):
        """生成给 LLM 使用的工具结果（纯内容，不含格式前缀）
        
        标准协议格式由外层 action_executor.py 的 _prefix() 方法添加。
        action 字段已表明成功/失败状态，此处不再重复。
        """
        if self.struct_rst and (self.struct_rst.get("_mcp") or {}).get("raw_name") in {
            "query_data", "download_data", "catalog_search", "list_rules", "inspect_rules", "run_sql",
        }:
            # 新问数工具只向模型传递紧凑业务 JSON，原工具保持原有输出方式。
            payload = {k: v for k, v in self.struct_rst.items() if k != "_mcp"}
            if (self.struct_rst["_mcp"]["raw_name"] == "query_data"
                    or self.struct_rst["_mcp"].get("presentation") == "query_data"):
                from metis.tool.catalogs_analysis.query_data_presentation import model_payload
                payload = model_payload(self.struct_rst)
            elif self.struct_rst["_mcp"]["raw_name"] == "download_data":
                from metis.tool.catalogs_analysis.business_presentation import model_view
                payload = {k: v for k, v in model_view(self.struct_rst).items() if k != "_mcp"}
            elif self.struct_rst["_mcp"].get("workflow") == "v25":
                from metis.tool.catalogs_analysis.investigation_runtime import model_evidence
                payload = model_evidence(self.struct_rst)
            return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if self.status == 'Fail':
            result = f'{self.msg}\n'
            result += f'错误信息: {self.error_msg}'
            if self.struct_rst and (self.struct_rst.get("diagnostic") or self.struct_rst.get("error")):
                result += '\n' + json.dumps(self.struct_rst, ensure_ascii=False, default=str)
        else:
            # 如果存在 struct_rst 且有内容，优先使用结构化数据
            if self.struct_rst and len(self.struct_rst) > 0:
                result = f'{self.msg}\n'
                result += f'```json\n{json.dumps(self.struct_rst, ensure_ascii=False, indent=2)}\n````\n'
            # 否则使用 responses 字段
            elif self.responses and len(self.responses) > 0:
                result = f'{self.msg}\n'
                result += f'执行结果:\n'
                for r in self.responses:
                    if r['type'] == 'table':
                        # 检查是否有 file_path 字段
                        if 'file_path' in r and r['file_path']:
                            file_name = r['file_path']
                            # 使用 csv 模块读取文件
                            with open(file_name, 'r', encoding='utf-8') as f:
                                reader = csv.reader(f)
                                rows_data = list(reader)
                                rows = len(rows_data) - 1  # 减去表头
                                cols = ','.join(rows_data[0]) if rows_data else '未知'
                            if 'cols' not in r:
                                pass  # cols 已从文件读取
                            else:
                                cols = r['cols']
                            if 'rows' not in r:
                                pass  # rows 已从文件读取
                            else:
                                rows = r['rows']
                            result += f'生成表格文件: {r["file_path"]}. 该文件包括{rows}行，列字段有: {cols}.\n'
                        elif 'data' in r and r['data']:
                            # 直接使用 data 字段中的数据
                            if 'columns' in r:
                                cols = ','.join(r['columns'])
                            else:
                                cols = '未知'
                            rows = len(r['data'])
                            result += f'生成表格数据: 共{rows}行，列字段有: {cols}.\n'
                        else:
                            rows = r.get('rows', '未知')
                            result += f'生成表格数据: 共{rows}行.\n'
                    elif r['type'] == 'code':
                        file_name = r['file_path']
                        with open(file_name, 'r', encoding='utf-8') as file:
                            content = file.read()
                            result += f'生成python代码\n'
                            result += f'```python \n {content} \n```\n'
                    elif r['type'] == 'image':
                        result += f'生成图片文件: {r["file_path"]}\n'
                    elif r['type'] == 'txt':
                        result += f'生成文本文件: {r["file_path"]}\n'
                    elif r['type'] == 'file':
                        result += f'生成普通文件: {r["file_path"]}\n'
                    elif r['type'] == 'htmls':
                        result += f'使用如下地址访问应用: {r["web_url"]}\n'
                    else:
                        result += f'{r["content"]}\n'
            else:
                # 如果既没有 struct_rst 也没有 responses，只返回基本信息
                result = f'{self.msg}\n'
        return result

    def gen_human_msg(self):
        """生成给人看的工具结果（纯内容，不含格式前缀）
        
        标准协议格式由外层 action_executor.py 的 _prefix() 方法添加。
        """
        if self.status == 'Fail':
            result = f'调用失败!\n{self.msg}\n'
            result += f'错误信息: {self.error_msg}'
        else:
            result = f'调用成功!\n{self.msg}\n'
            if self.responses and len(self.responses) > 0:
                result += f'执行结果:\n'
                for r in self.responses:
                    if r['type'] == 'table':
                        file_name = r['file_path']
                        with open(file_name, 'r', encoding='utf-8') as f:
                            reader = csv.reader(f)
                            rows_data = list(reader)
                            rows = len(rows_data) - 1
                            header = rows_data[0] if rows_data else []
                            # 只显示前5行作为预览
                            preview = rows_data[1:6] if len(rows_data) > 1 else []
                        result += f'生成表格文件. 该文件包括{rows}行.\n\n'
                        if header:
                            result += '列: ' + ', '.join(header) + '\n\n'
                        if preview:
                            result += '前5行预览:\n'
                            for row in preview:
                                result += ' | '.join(str(c) for c in row) + '\n'
                            result += '\n'
                    elif r['type'] == 'image':
                        result += f'生成图片文件: {r["file_path"]}\n'
                    elif r['type'] == 'txt':
                        file_name = r['file_path']
                        with open(file_name, 'r', encoding='utf-8') as file:
                            content = file.read()
                            result += f'生成文本文件: {r["file_path"]}.\n\n'
                            result += f'{content}\n\n'
                    elif r['type'] == 'file':
                        result += f'生成普通文件: {r["file_path"]}\n\n'
                    elif r['type'] == 'code':
                        file_name = r['file_path']
                        with open(file_name, 'r', encoding='utf-8') as file:
                            content = file.read()
                            result += f'生成python代码:\n\n'
                            result += f'```python \n {content} \n```\n\n'
                    elif r['type'] == 'htmls':
                        result += f'使用如下地址访问应用: {r["web_url"]}\n\n'
                    else:
                        result += f'{r["content"]}\n\n'
        return result
    def gen_api_msg(self):
        if self.status == 'Fail':
            result = f'{self.error_msg}'
            return result
        else:
            results = []
            if self.responses and len(self.responses) > 0:
                for r in self.responses:
                    if r['type'] == 'json':
                        content = r['content'].replace('json', '')
                        content = content.replace('```', '')
                        results.append({"tool_name": self.tool_name, "answer": content})
                    elif r['type'] == 'image':
                        results.append({"tool_name": self.tool_name, "answer": r['file_path']})
                    elif r['type'] == 'table':
                        results.append({"tool_name": self.tool_name, "answer": r['file_path']})
                    elif r['type'] == 'markdown':
                        results.append({"tool_name": self.tool_name, "answer": r['content']})
                    elif r['type'] == 'python':
                        results.append({"tool_name": self.tool_name, "answer": r['content']})
            return json.dumps(results, ensure_ascii=False)

class CLIResult(ToolResult):
    """A ToolResult that can be rendered as a CLI output."""


class ToolFailure(ToolResult):
    """A ToolResult that represents a failure."""


class AgentAwareTool:
    """Mixin for tools that need access to the agent instance.

    Uses contextvars instead of instance attributes to avoid being stripped
    by Pydantic model_validate during tool execution.
    """
    @property
    def agent(self) -> Optional[Any]:
        return _current_agent.get()

    @agent.setter
    def agent(self, value: Any) -> None:
        _current_agent.set(value)
