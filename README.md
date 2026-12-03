# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 班次剩余运力

承运商资料里的「运力规模」只是全部规模，无法回答采购员「这一班、这辆车还能接多少吨」。
班次载量接口按 **发车时段（班次）+ 车辆实际车载吨数** 维护可报价载量清单，并把报价的
申报吨数原子地占用 / 释放到同一承运企业、同一班次的余量上：

* 任何时刻 `已占载量 + 可用余量 = 车辆实际车载吨数`，不会超卖；
* 乙车的余量不会替甲车承担报价，跨企业、跨班次、跨车辆的确认一律拒绝；
* 同一报价编号重复确认返回同一笔载量结果（幂等）；
* 撤销生效后余量立即回补，下一次筛选即可看到真实可用吨数；
* 占用明细可查到采购员、运输单号与申报吨数，并发竞争同一班余额时可核对归属；
* 受理后由调度分配实际车辆，已派车的占用不能直接撤销。

```sh
# 查 12 吨车：只返回该班次余量足够的载量
curl 'http://127.0.0.1:8000/api/capacity/slots?carrier=甲企业&shift=早班&min_tons=12'

# 确认报价：申报吨数关联到可报价载量清单并占用同班余量
curl -X POST http://127.0.0.1:8000/api/capacity/quotes -H 'Content-Type: application/json' \
  -d '{"报价编号":"Q-9","申报吨数":9,"载量编号":"SLOT-JIA-AM-01","采购员":"采购员B","运输单号":"S-9"}'

# 撤销 / 受理 / 派车（派车由调度分配实际车辆）
curl -X POST http://127.0.0.1:8000/api/capacity/quotes/LEG-10/release
curl -X POST http://127.0.0.1:8000/api/capacity/quotes/Q-9/actions -H 'Content-Type: application/json' -d '{"action":"受理"}'
curl -X POST http://127.0.0.1:8000/api/capacity/quotes/Q-9/actions -H 'Content-Type: application/json' -d '{"action":"派车","车辆编号":"甲A-777"}'

# 占用明细：谁已占用某班次余额
curl 'http://127.0.0.1:8000/api/capacity/allocations?slot_code=SLOT-JIA-AM-01'
```

示例台账：甲企业早班 18 吨中 10 吨被 `LEG-10` 暂占，乙企业早班另有 12 吨。
`GET /api/capacity/slots/{载量编号}/remaining` 返回单车的容量、已占与可用吨数；
`PATCH /api/capacity/slots/{载量编号}` 可调整实际车载吨数（不得低于已占载量）。

业务拒绝映射为 HTTP 状态码：载量不存在 404，超余量 / 跨企业 / 重复编号冲突 409，
参数缺失或非法 422。数据与工作台共用 `WORKBENCH_DB`（默认 `backend/runtime/workbench.sqlite3`）。

