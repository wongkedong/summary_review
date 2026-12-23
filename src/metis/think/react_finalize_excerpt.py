"""从 MetisAI/metis/think/react.py 按原始行号摘录的最终总结/收尾相关代码，仅供审阅。
完整文件请查看 MetisAI/metis/think/react.py；下列每段前标注源行号。
"""

# ===== 源文件 MetisAI/metis/think/react.py 第 214-284 行 =====
    def _closing_system_message(self, instruction: str) -> Message:
        """正常与强制收尾共用运行时约定，避免丢失问数字段翻译协议。"""
        prompts, _ = workflow_runtime(self.funcs, self.component_name, self.tool_usage_history)
        return Message.system_message("\n\n".join([self.system_prompt, *prompts, instruction]))

    async def _finalize_response(self, content: str) -> str:
        """先修复数据引用，再独立补译字段；补译模型不能接触或重写业务正文。"""
        self._report_stage("agent_finalizing", "智能体正在最终总结方案", main_agent_only=True)
        from metis.tool.catalogs_analysis.query_data_presentation import (
            needs_model_annotations, query_entries, model_payload)
        from metis.tool.catalogs_analysis.query_data_narrative import (
            merge_presentation_repair, narrative_issues)
        if needs_model_annotations(content, self.tool_usage_history, include_translations=False):
            logger.info("问数最终数据引用不完整，进行一次专用交付补充")
            try:
                entries = query_entries(self.tool_usage_history)
                queries = []
                for index, body in enumerate(entries, 1):
                    payload = model_payload(body)
                    queries.append({"query": index, "question": body.get("_metisai_question"), "result": payload})
                # 只提供本轮证据，不让旧轮次的 Python 调用或旧结果诱导重复计算。
                evidence = {"question": _latest_user_question(self.context), "queries": queries,
                    "draft": content, "presentation_issues": narrative_issues(
                        content, self.tool_usage_history, include_translations=False),
                    "computed_results": [getattr(row.get("result"), "struct_rst", {}) for row in self.tool_usage_history
                        if isinstance(row, dict) and row.get("tool_name", "").rsplit("__", 1)[-1] == "py_exec"
                        and getattr(row.get("result"), "status", None) == "Success"]}
                messages = [Message.user_message(json.dumps(evidence, ensure_ascii=False, default=str))]
                system_msgs = [self._closing_system_message(
                        "只调用query_data_present提交最终答复，不再查询、下载或执行Python。"
                        "body填写Markdown正文，原样复制queries中有效的data_block_token并独占一行。"
                        "严禁自行输出任何表格及Markdown表头、分隔行、数据行，包括计算分析表和代码块或引用中的表格。"
                        "禁止自行输出实际观察日期提示、筛选条件或筛选规则；表格、日期和筛选规则只能由程序根据数据块生成。"
                        "draft已有有效引用时保留其正文；缺少引用时，把手写查询表和重复数值答案替换成数据块，"
                        "保留有依据的口径和分析，不新增计算。"
                        "本次只修复数据引用，缺失的中文字段译名由后续独立补译处理。")]
                from metis.tool.catalogs_analysis.query_data_workflow import presentation_tool
                tool = presentation_tool(self.tool_usage_history, finalizing=True)
                if tool and callable(getattr(self.llm, "ask_tool", None)):
                    response = await self.llm.ask_tool(messages=messages, system_msgs=system_msgs,
                                                       tools=[tool], tool_choice="required")
                    calls = [call for call in response.tool_calls or [] if call.function.name == "query_data_present"]
                    repaired = calls[-1].function.arguments if calls else response.content
                else:
                    repaired = await self.llm.ask(messages=messages, system_msgs=system_msgs)
                if repaired:
                    content = merge_presentation_repair(content, repaired, self.tool_usage_history)
                if needs_model_annotations(content, self.tool_usage_history, include_translations=False):
                    logger.warning("问数数据引用补充仍不完整，保留程序生成的数据展示")
            except Exception as exc:
                logger.warning("问数展示补充不可用，保留原始数据展示：{}", type(exc).__name__)
        from metis.tool.catalogs_analysis.query_data_translation import translate_missing_columns
        content = await translate_missing_columns(
            self.llm, content, self.tool_usage_history, _latest_user_question(self.context))
        reply = workflow_final_reply(content, self.tool_usage_history)
        # 模型偶尔把目录编码当成最终答案；没有业务正文时不能把内部编码展示给用户。
        if sql_analysis_enabled(self.funcs):
            catalog_codes = {"gd_asset_management"}
            try:
                from metis.tool.catalogs_analysis.autonomous_state import task_context
                state_code = (task_context() or {}).get("catalog_code")
                if state_code:
                    catalog_codes.add(str(state_code).strip())
            except Exception:
                pass
            if str(reply or "").strip().strip("`").strip() in catalog_codes:
                logger.warning("目录分析收尾仅返回目录编码，已替换为缺少查询证据的业务提示")
                reply = "本轮尚未取得可核实的查询结果，请稍后重试。"
        # 调用限制和失败记录保留在执行日志，最终答复仅说明实际影响业务答案的缺口。
        return reply


# ===== 源文件 MetisAI/metis/think/react.py 第 329-347 行 =====
            # 待确认和终止动作由程序立即交付，不能再让模型代答后替换确认单。
            from metis.tool.catalogs_analysis.query_data_workflow import workflow_reply as query_data_reply
            final_reply = query_data_reply(self.tool_usage_history)
            if final_reply is not None:
                self.context.append(Message(role="assistant", content=final_reply,
                    component=self.component_type, action=ActionType.FINAL, component_name=self.component_name))
                yield self._prefix(ActionType.FINAL, final_reply)
                return

            loop_guard_reason = self._tool_loop_guard_reason()
            if loop_guard_reason:
                logger.warning(f"🛑 工具循环保护触发: {loop_guard_reason}")
                self._report_stage("agent_finalizing", "智能体正在最终总结方案", main_agent_only=True)
                final_reply = await workflow_reply(self.tool_usage_history, self.context, self.llm)
                if final_reply is not None:
                    self.context.append(Message(role="assistant", content=final_reply,
                        component=self.component_type, action=ActionType.FINAL, component_name=self.component_name))
                    yield self._prefix(ActionType.FINAL, final_reply)
                    return

# ===== 源文件 MetisAI/metis/think/react.py 第 584-605 行 =====
                presentation_calls = ([call for call in response.tool_calls or []
                                       if call.function.name == "query_data_present"] if presentation else [])
                if presentation_calls and len(presentation_calls) == len(response.tool_calls):
                    final_response = await self._finalize_response(presentation_calls[-1].function.arguments)
                    final_content, _ = self._process_memory_reference(final_response)
                    self.context.append(Message(role="assistant", content=final_response,
                        component=self.component_type, action=ActionType.FINAL, component_name=self.component_name))
                    yield self._prefix(ActionType.FINAL, final_content)
                    return
                if presentation_calls:
                    # 查询和交付同时出现时先处理真实工具，防止丢弃尚未执行的子问题。
                    response.tool_calls = [call for call in response.tool_calls if call not in presentation_calls]

                if self._presentation_query_python_call(response):
                    logger.warning("问数结果已返回，忽略空程序或纯展示单位换算，进入结构化展示收尾")
                    final_response = await self._finalize_response(response.content or "")
                    final_content, _ = self._process_memory_reference(final_response)
                    self.context.append(Message(role="assistant", content=final_response,
                        component=self.component_type, action=ActionType.FINAL, component_name=self.component_name))
                    yield self._prefix(ActionType.FINAL, final_content)
                    return


# ===== 源文件 MetisAI/metis/think/react.py 第 608-639 行 =====
                if not (response.content or "").strip() and not response.tool_calls:
                    empty_content_streak += 1
                else:
                    empty_content_streak = 0
                if empty_content_streak >= 3 and len(self.tool_usage_history) >= 2:
                    logger.warning("⚠️ 模型连续三轮未生成正文或工具调用，强制基于已有工具结果收尾")
                    self._report_stage("agent_finalizing", "智能体正在最终总结方案", main_agent_only=True)
                    guard_prompt = (
                        "模型连续多轮未生成最终回答。请立即基于对话中已有的工具结果回答用户，"
                        "不要再调用任何工具；若已有结果足以回答就直接回答，不足则如实说明缺口。"
                    )
                    try:
                        final_response = await self.llm.ask(
                            messages=self.context,
                            system_msgs=[self._closing_system_message(guard_prompt)],
                        )
                    except Exception as exc:
                        # 强制收尾是最后兜底，任何失败都不能抛出，否则整轮请求失败、前端报错。
                        # 收尾模型本就因 function call 异常不可用，失败时用固定文案干净结束。
                        logger.warning(f"强制收尾时模型不可用，使用兜底说明：{exc}")
                        final_response = ""
                    if not (final_response or "").strip():
                        final_response = "本次查询已执行，但模型未能生成最终回答，请查看上方过程或稍后重试。"
                    final_response = await self._finalize_response(final_response)
                    final_content, _ = self._process_memory_reference(final_response)
                    self.context.append(Message(
                        role="assistant", content=final_response,
                        component=self.component_type, action=ActionType.FINAL,
                        component_name=self.component_name,
                    ))
                    yield self._prefix(ActionType.FINAL, final_content)
                    return

# ===== 源文件 MetisAI/metis/think/react.py 第 649-664 行 =====
                if response.content:
                    if not response.tool_calls:
                        response.content = await self._finalize_response(response.content)
                        # 无 tool_calls：这是最终回复，需要添加到 context
                        clean_msg = Message(
                            role="assistant",
                            content=response.content,
                            reasoning_content=reasoning_content,
                            component="agent",
                            action="final",
                            component_name=self.component_name
                        )
                        self.context.append(clean_msg)

                        # 处理关键记忆引用标记（移除标记并更新 LRU）
                        final_content, _ = self._process_memory_reference(response.content)

# ===== 源文件 MetisAI/metis/think/react.py 第 1039-1046 行 =====
        # 即使待确认出现在最后一步，也直接交付，不能再调用模型生成确认答案。
        from metis.tool.catalogs_analysis.query_data_workflow import workflow_reply as query_data_reply
        final_reply = query_data_reply(self.tool_usage_history)
        if final_reply is not None:
            self.context.append(Message(role="assistant", content=final_reply,
                component=self.component_type, action=ActionType.FINAL, component_name=self.component_name))
            yield self._prefix(ActionType.FINAL, final_reply)
            return

# ===== 源文件 MetisAI/metis/think/react.py 第 1060-1075 行 =====
                    "未完成原因和下一步；不得把预览当作完整结果，也不要调用工具。")
                final_response = await self.llm.ask(messages=self.context, system_msgs=[closing_prompt])
            except Exception:
                from metis.tool.catalogs_analysis.autonomous_state import task_context
                state = task_context() or {}
                final_response = ("本轮分析未能完成。已保存任务编号 "
                                  + str(state.get("task_id") or "未知")
                                  + "；可恢复后按原请求编号检查执行状态。")
        from metis.tool.catalogs_analysis.query_data_presentation import query_entries
        if final_response or query_entries(self.tool_usage_history):
            final_response = await self._finalize_response(final_response or "")
            # 处理关键记忆引用标记（移除标记并更新 LRU）
            final_content, _ = self._process_memory_reference(final_response)
            # yield 给前端，带最终响应前缀
            yield self._prefix(ActionType.FINAL, final_content)
            # 保存到context时不要前缀，避免累积
