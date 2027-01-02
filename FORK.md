# 这个 fork 改了什么,为什么

起点是上游 `e79265e8`,之后定期合入上游(§4.5);当前基点看 `git merge-base HEAD upstream/master`。
上游 Zun 从 2021 年起是纯维护状态,所以合并便宜,分歧点也就值得逐条记下来——否则半年后没人分得清哪行是上游的、哪行是我们的。

**唯一分支是 master,直接在上面开发。**曾经散成六条 feature 分支,合回时其中
两条已被主线重做取代,只换来冲突。开分支前先想清楚它要跟谁并行;没有并行就不要开。

---

## 一、这个 fork 服务于什么

KNaaS 的 B2' 算力线:租户的 Kubernetes pod 落成 Zun capsule(Kata 隔离,租户零
worker 节点)。上游的 Zun 是"应用容器服务",心智模型对齐 Nova——容器即虚机,
有终端、能 attach。我们要的是另一半:**capsule 作为 pod 的执行后端**,由
kubezun(virtual-kubelet provider)驱动。

两者不冲突,而且都要保留 —— 见 §4。后来又多了第三个使用者:DaaS 网关(docker/podman 命令落成
Zun 容器),§4.11 以后大部分 container 侧的改动是为它做的。

## 二、维护边界

| 区域 | 状态 |
|---|---|
| capsule + CRI driver + zun-cni | **主干**,我们的改动几乎都在这里 |
| Container API + DockerDriver | **主干**:生产的 container 就跑在它上面(dockerd + kata),DaaS 网关靠它。曾先后划为"不维护区"和"在 CRI 上重建",都已作废(§4.2) |
| kuryr_network | 生产的 container 网络在用,坏了就修,不加功能 |

⚠️ **实验环境的 `/opt/stack/zun` 全是手改的工作树**(HEAD = 上游基点 + 未提交
改动),所以"在跑什么"只能算哈希、不能看 git。查证运行时行为要上计算节点
(04/05/06),不要查控制面 node-01——它的 `container_driver` 与计算节点不同,
`cri/driver.py` 在那台上是死代码。

## 三、已经做了什么

按"上游没有 → 我们加了"分组。每条都实测过;没实测的不在这里。

### 3.1 capsule 作为 pod 后端所必需的

- **securityContext 落到运行时**(`cri/driver.py:_linux_security_context`)。
  runAsUser/runAsGroup/fsGroup/readOnlyRootFilesystem/allowPrivilegeEscalation/
  capabilities/seccompProfile。⚠️ 它存在 `healthcheck` 列里,不是 capsule 的
  annotations——API 会用生成名覆盖 capsule 容器的名字,按名字做键永远匹配不上,
  结果是每个容器都以 root 跑且根文件系统可写,**静默地**。
- **capabilities 白名单**(`[container_driver] allowed_capabilities`,默认只
  `NET_BIND_SERVICE`)。API 校验一次,driver 再校验一次:即使被绕过的 spec 进了
  数据库,也到不了运行时。
- **探针**:CRI 路径 fork 出 ExecSync;httpGet/tcpSocket/gRPC 由调用方改写成对
  容器自身的 exec——探针没法从别处够到容器。
- **DNS**:sandbox 的 resolver 由创建者用 annotation 指定
  (`kubezun.kubezoo.io/dns-searches` / `kubezun.kubezoo.io/dns-nameservers`)。上游 CRI driver 完全
  不配 DNS,capsule 会继承子网的解析器,而那台解析器不认识集群内的名字。
- **单字符容器名/ 卷名**:上游 schema `minLength: 2`,而 Kubernetes 允许一个
  字符。⚠️ 长度和 pattern 都要改——原 pattern `^[a-zA-Z0-9][a-zA-Z0-9_.-]+$`
  自己就要求了第二个字符。

- **capsule 模板收 `securityGroups`**(与 `nets` 并列)。驱动**早就**在读
  `capsule.security_groups` 并传给 port(`cri/driver.py:323-330`),`network/neutron.py:110-113`
  的创建分支也早就会把它写进 port——**只差 API 没地方说这件事**,于是每个 capsule 都
  落到项目的 default 组,这正是"同租户所有 namespace 互通"的直接原因。
  组名在**请求时**就解析成 id(限定在调用者自己的 project 内),不存在的组当场 400
  并点名;放到挂载时才解析,租户看到的会是一个"没说原因就死掉的 pod"。
  ⚠️ **空列表和不写不是一回事**:不写 = 没意见(Neutron 塞默认组),空 = 什么都不放行。
  两者原来都被折叠成 `None`,于是**"要求谁都够不到"变成了"谁都能够到"**——正是执行
  隔离的那条路上,朝着放行的方向错。

### 3.2 存储

- **emptyDir 卷种**(`volume/driver.py:EmptyDir`)。随 capsule 生灭,被挂载它的
  每个容器共享;`medium: Memory` 是 tmpfs,尺寸由内核强制。目录 0777,与 kubelet
  一致——capsule 不知道镜像用哪个 uid,更严的权限会让非 root 工作负载写不了自己
  的暂存目录。
- **NFS 卷种**(`volume/driver.py:NFS`),服务 ReadWriteMany。⚠️ Cinder 的
  multiattach **不是** RWX:它共享块设备而非文件系统,两个写者会静默损坏 ext4。
  **节点自授权模型**:attach 时用请求上下文(租户自己的 token)给本节点 `/32`
  授权,detach 时最后一个挂载走了才回收;永不授权子网。
  这是**宿主机挂载**的路径。`[volume] guest_volume_runtimes` 列出的运行时下由胶囊自己的
  VM 挂载,按项目授权,开 `storage_tls` 后按证书身份授权,见 §七 2026-12-13、12-14 两条
  (测试床已通过,⚠️ 未上生产)。
- **容器停下后放开"启动时才挂"的卷**(2026-12-21,Docker 和 CRI 驱动):mounts 带 `attach_at_start`(API 1.72)的 Cinder 卷,
  容器 stop 之后(或没有重启策略的容器自己退出、节点事件监听发现它停了之后)节点把卷卸掉、从 Cinder 解除、清空映射的
  `connection_info`,映射保留——回到"等下一次启动"的状态,下次 start 走原有的 `_attach_volumes_at_start`。和 docker 一致
  (moby `daemon/start.go` Cleanup:容器每次退出都 Unmount 卷,启动再 Mount;卷的"引用"到容器删除才释放)。
  起因:Portainer 的 Recreate / Duplicate 是"停旧→建新→启新→删旧",停止的旧容器占着卷,新容器启动被拒。
  - 只放开**直通给 VM 的卷**(`uses_block_passthrough`)。节点挂载的卷不放:它的 bind 源目录不存在时 dockerd 会自己建一个空目录,
    万一下次启动前没挂上,容器会写到节点上;直通卷的 bind 源不存在时 dockerd 拒绝启动。
  - 有重启策略(非 `no`)的容器自己退出时不放:dockerd 会不经过 Zun 直接把它拉起来。主动 stop 一律放。
  - 放不开(设备还被 VMM 开着超时等)只记 WARNING,停止照常成功,卷保持挂着,下次停止再试。
  - 没带 `attach_at_start` 的卷(API 直接创建的容器、胶囊)行为不变。停止期间卷在 Cinder 里是 available,
    调用方要自己防止它被删(DaaS 网关按自己的记录拒绝 `docker volume rm`)。
  - **CRI 驱动**(同日补上):普通容器停止后沙箱(Kata VM)还在跑,卷还插在 VM 里。所以放卷之前驱动先
    `StopPodSandbox`(`part_from_volumes`;只停不删——停着的沙箱还留着容器写过的东西),卷随 VM 关掉而拔出,再解除。
    下次 start 发现沙箱不在运行,走已有的 `_move_to_a_new_sandbox`:用原来的 Neutron 端口建新沙箱(地址不变)、
    带卷建容器、把旧容器的可写层搬过去、删旧沙箱。代价:这种容器停止后再启动要多等一次 VM 启动;停止期间不占 VM。
    2026-12-29 起(`70b56854`)没有卷的普通容器也一样:停止、或自己退出且重启策略不会再拉起时,沙箱都停掉
    (驱动属性 `machine_outlives_container`)。之前每个停止的容器占宿主机约 200 MB,地址还能 ping 通。自己退出的由每分钟
    的巡检发现,放在巡检之外逐个处理。同一沙箱只停一次(运行时每次都会重新拆网络,约 1.6 秒)。测试床实测再启动约 8 秒,
    与 Docker 驱动相同;`reboot` 不换沙箱,仍约 1.3 秒。胶囊不受影响。
  - CRI 没有运行时事件可听,容器自己退出是周期同步(`sync_container_state`,默认 60 秒)发现的:每个停着的容器在
    它停着期间被看一次(`_release_those_found_stopped`),不靠"状态变化"判断——查询请求也会把记录更新成 Stopped,
    变化常常不是同步看到的。Docker 驱动下这一遍是空操作(事件已经处理过)。
  - 测试床实测(node-04,kata-iso,经 DaaS 网关用 docker 客户端):停止→卷给新容器用→删新容器→原容器再启动,
    卷里的文件、可写层、地址都在;写 300MB 不 sync 立即停止再启动两轮 sha256 一致;停止状态下 `docker volume rm` 被拒;
    自己退出的容器约一分钟内放开,再启动后卷和可写层都在。12-22 补测(镜像 362f3387):两块网卡(停止状态下
    经 API 接第二个 Neutron 网络)的容器两轮"停止→卷给新容器→再启动",两个地址、卷、可写层都不变;`--restart always` 的容器被 stop 后同样放开、
    再启动正常;rebuild、增删安全组正常。⚠️ 带重启策略的容器自己退出不放卷(Docker 驱动下有意为之:dockerd 会不经过 Zun 把它拉起来),`on-failure:N` 用完次数最终停下后
    也不放,而网关对已停止容器的 stop 直接返回、不到 Zun,所以这时只有删容器才能放开卷。没测:胶囊(不走这段代码)。
  - **CRI 驱动下不会再被拉起的容器也放卷**(2026-12-24,`CriDriver.brings_back`):CRI 驱动的重启是 Zun 自己做的,它知道哪些不会再拉起——
    `on-failure` 正常退出(退出码 0)或重试次数用完。这两种停下后和没有重启策略的容器一样放卷;`always` / `unless-stopped`、
    `on-failure` 还有重试次数、退出码未知的照旧不放。还会被拉起的容器每次同步都重新看一遍(它可能在两次同步之间跑完了最后一轮),
    确定不会再拉起后才只看一次。Docker 驱动不变。测试床实测(node-04,镜像 78a73677,经网关用 docker 客户端):
    `on-failure:3` 正常退出约一分钟内放卷;`on-failure:2` 失败两次重试后约一分钟内放卷;`always` 反复重启 19 次期间卷一直占着。
- **CRI 驱动下已停止容器的 `docker cp` 明确拒绝**(2026-12-24):CRI 驱动的复制是在容器里跑 tar,容器停了就没有东西可跑。
  原来运行时拒绝 exec 的错误原样抛出,`docker cp` 得到 500 "Internal Server Error"。现在是 409,并说明"容器没在运行,先启动它"。
  ⚠️ 这是和 Docker 驱动的一处差异:Docker 驱动(以及原生 docker)可以从已停止的容器复制。要对齐得在节点上直接读容器的文件系统
  (镜像层 + 可写层),等于让宿主机内核去解析租户可控的文件系统,没有做。
  抛出冲突时不能带着运行时的原始错误(异常链):远程调用会把整条链带给调用方,网关从里面取到了运行时那句原话。
  测试床实测(node-04,镜像 f3e4938f,经网关用 docker 客户端):3 个已停止容器复制进、出都得到这句原因;启动后复制正常;Docker 驱动节点上已停止容器照常能复制。
  网关侧要配合(openstack-daas `NotRunning`):Zun 的拒绝后面跟着远程调用的堆栈,网关按"泄露内部信息"整段拦掉,所以原因由网关自己说;
  `docker cp` 往里复制前先发的 HEAD 没有正文,任何拒绝都被客户端当成"no such directory",网关对它照目录回答,让客户端在随后的 PUT 里读到原因。
- **胶囊计入租户配额**(2026-12-24,`_taking_from_quota` / `size_capsule_within_quota`):胶囊原来完全不计入配额、创建也不检查——
  `count_usage` 只数普通容器。现在一个胶囊算 1 个 `containers`,`cpu`/`memory`/`disk` 按整个胶囊的合计(模板里各成员 `requests` 的合计,
  `disk` 含 emptyDir 的 sizeLimit),成员不重复计;和 Container API 的普通容器共用同一组四项上限(项目在数据库里有值用它,否则用 `[quota]` 默认)。
  用户定:合并一组、不加开关、升级后存量胶囊直接计入(超限的项目不动,只是新建被拒)。
  - 胶囊记录是先建的(要它的 id),那时只算 1 个;成员读完后在项目的配额锁下一次认领 cpu/memory/disk,发生在建卷和找节点之前。
    超限返回 403 `Quota exceeded for resources: ['cpu', ...]`(和普通容器同一格式),记录、成员一起丢弃。
  - 已释放的胶囊(`status_detail = released`)不计;只是 Stopped 还没释放的仍计(约一分钟内释放)。
  - 读用量:`GET /v1/quotas/<project>?usages=True`(admin_or_owner,租户自己可读)。
  - ⚠️ 默认上限下 `disk` 最先撞:没写大小的容器按 `default_disk`(10 GiB)计,默认 `disk` 上限 100 GiB,约 10 个单容器胶囊就满。
  - 测试床实测(b2fd32a7 之前的 1fcac1d0):用量正确;超 cpu、超个数 403 且不留记录;租户自己改配额 403;Never 胶囊结束并释放后额度让出。
    kubezun 回归:配额满时 Pod 等待重试,删一个后 39 秒补上;Job 连续起 Pod 短暂撞上未释放的那个,重试后完成。
- **容器的磁盘包含镜像**(2026-12-24,`[DEFAULT] disk_holds_image`,默认关;`zun/image/guard.py` 的 `room`/`writable`/`pulling(room=)`):
  原来容器的 `disk` 只是可写层上限,镜像多大都不算:镜像占节点的空间没有任何配额计它,调度按 `disk` 给节点记账也不知道它,
  于是会把容器调度到镜像放不下的节点上。用户定的口径:**租户占的空间都算租户的**,和 Nova 容器驱动"规格根盘包含镜像"一致。
  打开后:`disk` = 镜像 + 可写层。
  - 镜像按**打包(压缩)大小**算,即 Harbor 里显示的、清单里各层 size 之和,和 `image_size` 配额量的是同一个数——租户创建前自己看得到。
    解压后的实际占用没人能事先知道;这部分差额由平台承担,和层共享省下的空间是同一笔账的两头(用户 2026-12-24 定)。
  - 镜像打包大小 ≥ `disk` 时在**拉取前**拒绝:`ImageLargerThanDisk`(`ImagePullRefused` 的子类),
    "The image could not be pulled: it is X GiB compressed, and the disk of N GiB asked for holds the image and what the container writes. Ask for M GiB or more"
    (X 一位小数,N、M 整数,M = floor(X)+1)。DaaS 网关把它换成 400 和 `--storage-opt size=MG`。
  - 可写层上限 = `disk` − 镜像打包大小,按字节:Docker 驱动给 `storage_opt size=<字节>`,CRI 给快照的 max-size 标签。
  - 配额的 `disk` 和 placement 的 DISK_GB 记法不变(仍按 `disk`),于是自然包含了镜像。
  - 只对经 `[image_cache]` 拉的镜像生效(拉取前从清单知道大小);其它镜像按 0 计。胶囊自己的沙箱镜像是运营的,不计;胶囊成员按容器同样处理。
  - 镜像大小不存进记录:每次建容器(含重启重建)前都会重新向 Harbor 定位镜像,用当次的大小;Always 策略下镜像变大会在重启时被拒。
  - 存量容器不变(Docker 的上限是创建时定的);CRI 成员重启重建时按新规则重新算。
  - 测试床实测(04 CRI/Kata、06 Docker,9331b2d7,`disk`=1):3.4 GiB 的镜像两条路径都在拉取前被拒,docker 客户端看到
    "the image is 3.4 GiB compressed, and a container's size of 1G holds its image ... ask for --storage-opt size=4G or more",不留容器;
    约 41 MB 的镜像,容器内看到的根文件系统比 2 MB 的镜像小约 39 MB(04:1011040K→971612K;06:1046424K→1006288K),写到上限即停。
  - 被拒的拉取(`ImagePullRefused` 一族:超 `image_size`、磁盘装不下镜像、节点没空间)原来在 zun-compute 里按 ERROR 带堆栈记三处,
    现在各记一条 INFO、不带堆栈(`Manager._say_not_created`),后台任务安静结束;其它失败照旧。测试床 7594a9b9:4 次拒绝,两台节点 0 条 ERROR。
- **每台节点的胶囊日志总预算**(2026-12-24,`[DEFAULT] cri_log_budget`,MiB,默认 0 = 不限):胶囊释放后不再占节点的任何额度,
  就没有东西限制已结束胶囊的数量,而每个容器留着最多 `cri_log_max_size × cri_log_max_files` 的日志在节点系统盘上,直到被删除。
  超过预算时,每次状态同步清一轮(`CriDriver.trim_logs`):只清已释放胶囊的日志,按日志最后写入时间从旧到新,一个胶囊的全部容器一起清,
  直到回到预算内。运行中的、还会再跑的、Container API 的普通容器只计数不清;光它们就超了时每次同步记一条 WARNING。
  - 被清的容器留一个标记文件 `<uuid>.log.gone`(随容器删除、孤儿文件清扫一起删)。读它的日志返回 **410** `LogsRemoved`:
    "The logs of <uuid> were removed to make room on its node.",不是空内容。没打印过东西的不清,照旧 200 空内容。
  - 测试床实测(node-04,临时设 3 MiB):四个各打印约 2 MB 后结束的胶囊依次被清并返回 410;运行中的保留;删除后标记一起删。
- **镜像在拉取和创建之间被节点清掉时重拉一次**(2026-12-21,`_do_container_create_base`):拉完到 `docker create` 之间镜像在节点上
  没有任何容器引用,节点上回收未用镜像的程序(生产是 dockerd DaemonSet 里每 5 分钟一次的 gc 容器)可能正好把它删掉,
  创建得到 "No such image"、容器直接失败。现在这种拒绝会重新拉取并再创建一次(只一次;驱动创建失败时已自行回退)。
  自己拉镜像的驱动(CRI)不走这里。生产实例:12-21 19:08:42 拉完,19:08:45 被 gc 删,19:08:46 创建失败。
  第一次创建拿到的是网络列表和卷表的副本:驱动边用边从列表里取走,重试时原列表已空(测试床实测出 `pop from empty list`,e9e4b389 修)。
  连续两次都被删时租户看到 `reasons.IMAGE_GONE`("镜像在创建前被节点移除,请重新创建"),不再是笼统的 NOT_CREATED。
  测试床 Docker 节点实测(每次拉取后立刻删一次镜像):7 次重拉全部建成、容器输出正常;每 3 秒删一轮时两次都撞上,租户拿到新提示。
  没测:CRI 驱动(不走这条路)、Glance 镜像驱动。
- **新接口通告自己的地址**(`cni/announce.py`,2026-12-21):CNI 配完地址后从沙箱的网络命名空间
  用接口自己的 MAC 发免费 ARP(IPv6 发 unsolicited NA),在 0/1/3 秒各发一次,后台线程,失败只记日志。
  Neutron 会把刚释放的地址马上分给下一个端口,邻居还记着旧 MAC,新沙箱头 5~15 秒被对端"找不到"
  (kubezun 测试床:连起 20 个胶囊,最多 10 个首批 DNS 查询超时;修后三轮 0/60)。真 k8s 的 CNI
  (ovn-kubernetes)也这么做。privsep 的 `zun.cni` 上下文为此加了 `CAP_NET_RAW`。IPv6 未实测。
- **普通容器挂共享**(Container API 1.77,2026-12-21):`mounts` 新增
  `{"type": "share", "source": <Manila 共享 ID>, "destination": ..., "read_only": ...}`。
  请求里只取共享 ID,导出路径由 API 用调用者的 token 向 Manila 查(取 preferred,没有就取
  第一条),节点挂载前再核对一次;共享必须属于本项目。**只走 VM 内挂载**:CRI 驱动 +
  `guest_volume_runtimes` 里的运行时 + 节点配了存储网络,否则拒绝——普通容器没有"租户自己
  的节点",不走宿主机挂载。Docker 驱动保留可选,遇到共享直接拒绝。调度靠
  `ShareVolumeFilter`(默认启用):CRI 驱动把 `share_volume_runtimes` /
  `share_volume_default` 两个标签报在主机 labels 里,不报的主机(Docker 驱动、旧版本)
  不接带共享的容器;不带共享的请求(含全部胶囊)直接放行。`size`、`volume_type`、
  `attach_at_start`、IO 限速、`mode/uid/gid` 对共享一律拒绝。共享不随容器删除。
  ⚠️ API 与节点必须指向同一个 Manila(`[manila_client]`),否则节点核对导出时 404。
  ⚠️ API 选的导出若不在节点的 `storage_tls_export_hosts` 里,节点会拒绝(未做成 API 侧筛选)。
  测试床 node-04(kata-iso、证书身份)已实测;按地址授权(非 TLS)路径未实测;⚠️ 未上生产。
- **fsGroup,两半缺一不可**:挂载后 chown 到组 + setgid,**并且** fsGroup 要进
  CRI 的 `supplemental_groups`。少任何一半症状完全一样——卷挂上了、属主看着对、
  每次写都 Permission denied,从 pod 里看和坏卷无法区分。
- **文件卷原地改写**(`capsule_update_file`)。为 service account token 续期而
  加:capsule 建成后不可变,而 token 会过期;重建 capsule 会重启工作负载并丢地址,
  exec 进去改需要 shell——**distroless 镜像没有 shell**,实测报
  `the file ls was not found`,恰好在最该照顾的镜像上失效。文件原地截断重写
  (不能 rename,那会断开 bind mount)。

### 3.3 可观测与运维

- **capsule stats**(`capsule_stats` + `/v1/capsules/{id}/stats`),CRI
  `ListContainerStats`,按容器给。CPU 是**累计纳秒计数器**,原样上报不转速率——
  只有调用方知道哪条早先读数属于同一个容器,而容器重启会把计数器清零。
- **流式 exec**(`_create_streaming_exec` + `zun-wsproxy` 上计算节点)。见 §4.2。
- **Placement 分配泄漏**:上游只在 `ResourcesUnavailable` 时归还分配,其他任何
  建容器失败都留下一条,无人回收。两节点实测攒到 414 条,节点报满而几乎没跑东西。
  修了创建路径 + 周期清扫。⚠️ 清扫在 `host_shared_with_nova` 时**不运行**:
  nova 的分配在同一个 RP 上,分不清哪条是自己泄漏的,而删掉一个在跑的实例的分配
  比留下泄漏坏得多。
- **孤儿节点资源清扫**:卷走了但挂载/rbd 映射留下。不是美观问题——映射着的 rbd
  镜像持有 Ceph watcher,Ceph 拒绝删除被 watch 的镜像,表现为"卷可用但删不掉,
  且没有任何东西看起来占着它"。两种形状都实际发生过。

- **shim 已死的 capsule 现在删得掉**。停止和删除原来写在同一个 try 里,而 shim 一没,
  `StopPodSandbox` 就去等一个没人应答的任务、`DEADLINE_EXCEEDED`,**把删除一起带走**。
  于是永远删不掉:每次重试都在等同一个不存在的 shim,记录还在、资源账还在,
  **而没有任何东西看起来占着它**——和 rbd watcher 同一形状。
  **删除才是目的,停止只是礼貌**,两者现在分开尝试(CRI 本来就规定
  `RemovePodSandbox` 要强制终止里面还在跑的东西)。实测:那批 8-06 起删不掉的,
  `DELETE` 从 500 变 204,租户 capsule 从 29 个降到 5 个(全部有 pod 在跑)。

### 3.4 镜像

- **`commit` 能推到 registry**(2026-08-28)。上游把上传目标**硬编码成 glance**
  (源码注释:*"Glance is the only driver that support image uploading"*)。
  镜像面是 registry 的部署上,这产出的是**存在但看不见的镜像** —— 不出现在镜像列表、
  不能按名字跑、不经任何镜像门禁。现在**仓库名指明了 registry** 就在节点上 commit 完
  再 push(判据用 docker 自己的规则:首段含点或冒号),其余仍走 glance,上游行为不变。
  - push 必须**流式读到底**:客户端把失败写在流里而不是抛出来,不读的话
    **被 registry 拒绝的上传会以成功收场**,调用方被告知有个并不存在的镜像在等它。
  - 凭据按**目标 host** 选,不按容器自己的 registry(那是镜像的**来源**)。
    拿一个 host 的凭据去推另一个,被拒为 `malformed HTTP Authorization header` ——
    既不点名 host 也不点名凭据,读起来像客户端坏了。没有匹配凭据就匿名推,
    失败是 `unauthorized`,说的是真话。
  - commit 同步、push 异步:commit 快且产出调用方要的 id,push 慢且与 id 无关。
    所以 202 的含义是"镜像做出来了",不是"已经到位了"。

## 四、双驱动:capsule 给 K8s,container 给 Horizon

**2026-08-11 定案。**

### 4.1 为什么

上游 Zun 的"容器即虚机 + 终端"服务的是**不需要理解 K8s 和集群概念的用户**:
在 Horizon 里点几下建一个容器,开个终端就能用。这条产品线有价值,不该因为我们
把重心放在 capsule 上就消失。

zun-ui 只用 Container API,终端只有 attach(`zun_ui/api/client.py:259`),而且
要求容器**创建时**就 `interactive=true`——终端是出生时决定的,这正是"容器即虚机"
的语义。

### 4.2 为什么不能直接用现成的 DockerDriver

> ⚠️ **本节的定案已被取代**:生产一直是 `container_driver = docker`(dockerd + kata)加 `capsule_driver = cri`。
> DockerDriver 没有废弃,到 2026-12-12 已有 72 个提交改过它。CriDriver 也实现了 ContainerDriver(§4.3),
> 但有几件事在 CRI 上做不到(§4.3.1),没有切换的计划。下文是 2026-08-11 的理由;其中两套镜像存储、
> 两套 kata sandbox 的代价仍然属实。

分派机制本来就是双的(`manager.__init__` 两个槽位,`_get_driver` 按对象类型分派),
配 `container_driver = docker` + `capsule_driver = cri` **零开发**就能让 zun-ui
的终端可用。但它给不了我们要的东西:

dockerd 管它自己那套 containerd(`moby` 命名空间),而 capsule 在 `k8s.io`。
装上 dockerd 之后是两套镜像存储、两套 kata sandbox、VMM 各起各的、资源账分裂,
并且在 containerd 之上再绕一层 dockerd——而 docker 自己用的就是 containerd。

**定案:废弃 DockerDriver,让 CriDriver 实现 ContainerDriver。**后端只有一套
containerd + kata + VMM,一份资源账。

**"废弃"不等于"破坏"**:`container/docker/driver.py` 整个 fork 期间零改动,
分派机制也没动,配 `container_driver = docker` 照样能跑。⚠️ 但共享代码上踩过一次:
为 CRI 改 wsproxy 时把 TLS 证书从 `CONF.docker.*` 挪成构造参数、又无条件下发了
运行时的子协议,两处都只有 docker 那条路会疼(远程 daemon 连不上、子协议不被认)。
现在由 `_target_options()` **按 URL 判别**——运行时给 `http://`,docker daemon 给
`ws://`,各拿各需要的。**改共享代码时要问的不是"我这条路对不对",而是"另一条路
还在不在"**。

### 4.3 为什么这比想象的近

**在 CRI 上,一个"容器"就是只有一个容器的 capsule。**CriDriver 已经在做建
sandbox、建容器、起停、挂卷、取日志、exec、stats——那是 capsule 路径每天在跑的。
ContainerDriver 缺的 30 个方法大多是**薄适配**,不是新实现。

### 4.3.1 CRI 能做什么,做不到什么

**按能力划线,不按"薄不薄"猜。**⚠️ 曾把 pause/unpause 列进"第二档,都薄",
错在两头:它们不薄(CRI 没有这个 RPC),但也不是做不到(**containerd 有**)。

| ContainerDriver 方法 | 状态 |
|---|---|
| create/delete/start/stop/show/list/`get_websocket_url`/镜像 | 已实现并实测 |
| reboot / update / stats / top | 已实现并实测(CRI) |
| **pause / unpause / kill(带信号)** | 已实现并实测(**containerd task API**,见 §4.3.2) |
| **resize**(tty 尺寸) | **做不到**,见下 |
| **network_attach / network_detach** | **做不到**,见下 |
| commit / get_archive / put_archive | 已实现并实测(2026-08-30 补上,§4.3.1a) |

#### 真正做不到的两项(以及为什么不是"还没做")

- **`resize`**。终端尺寸**已经**能改——它走流内第五通道,`kubectl exec -it` 里
  实测好使。够不到的是**从流外面改**:REST 的 resize 是另一条连接,而 proxy 没有
  会话表把它和某个开着的流对上;运行时也没有这个调用。要做就是给 wsproxy 加会话
  跟踪,是架构改动不是补方法。**现在明确报错并说明原因**,不返回 500。
- **`network_attach` / `network_detach`**。沙箱的网络在创建时定死。kata 内部确实有
  `Sandbox.AddInterface`(`virtcontainers/sandbox.go:1245`),但 **shim 的管理接口
  只暴露 `/direct-volume/resize` 一类,不暴露它**;CRI 也不会对运行中的 sandbox
  重跑 CNI。要做就得绕开 CRI 直接操 os-vif + kata 热插,那是另一个架构决定。

#### 4.3.1a CriDriver 补齐的三类方法(2026-08-30,测试床实测)

`commit`/`push_image`、`get_archive`/`put_archive`、`add/remove_security_group`
原本只有 DockerDriver 有,CRI 节点上落基类的 `NotImplementedError`。现已补齐:

- **安全组**:容器的安全组在它的 neutron 端口上,运行时从来看不见。docker 驱动经 kuryr 去改,
  这个驱动的端口是自己建的,就自己改。实测:加/删在端口上真实生效,原有组不动。
- **`docker cp`**:kata 容器的文件系统在虚拟机里,宿主机上没有路径可写,两个方向都得在容器里跑 tar。
  读走同步 exec;**写不能走流式** —— containerd 只提供 `v4.channel.k8s.io`,
  **v4 没有任何帧能表示"stdin 结束"**,`tar -xf -` 于是永远等不到 EOF、调用挂到超时。
  改为分块经同步 exec 送入,每块自带退出码。⚠️ **块大小有硬上限**:实测命令总长
  64 KiB 可用、128 KiB 返回 exit 7 且 stderr 为空(说不出原因的拒绝),现取 32 KiB 原始数据。
  实测:1 MiB 二进制往返 md5 完全一致。
- **`commit`/`push`**:CRI 没有这两件事,越过它去用 containerd 的 diff/content/images
  三个服务。**层交给 diff 服务算**——容器里的删除在层里是 whiteout,拿 overlay 的 upperdir
  自己拼,committed 镜像会把租户删掉的文件带回来。推送没有 docker 守护进程可托付,直接走
  registry HTTP(已存在的 blob 不重传,基础镜像在同一 registry 其他仓库里的用 cross-repo mount)。
  实测:commit 3.8s 完成;**推送闭环已用 Harbor robot 账号验证** ——
  `cri-commit-test/proof:v6` 落到 Harbor(OCI manifest / 3.4 MB / 标签正确)。

  ⚠️ **自写 registry 客户端的代价:认证一处踩了四个坑,症状全是同一个 403。**
  1. 挑战按逗号切 —— `scope="repository:x/y:pull,push"` 的值里也有逗号,被切成
     `scope=...:pull` 外加一个凭空的 `push"` 字段。要按 `key="value"` 解析。
  2. **token 范围要按用途要,不能跟着挑战走** —— push 的第一个请求是 HEAD,
     挑战只说 `pull`;后面上传需要 `push`,而 registry 对"范围不足"回 **403 不是 401**,
     只认 401 的重试永远不会去换更好的 token。
  3. **Harbor 的 cookie 会压过 Bearer 头** —— 带 cookie 403、去掉 202(同一个 token)。
  4. 而且**清一次不够**:清完之后紧接着那个响应又把 cookie 种回来了。要全程拒收。

  ➡️ **已改用 containerd 的 transfer 服务,`registry.py` 整个删掉。**
  源 `ImageStore` → 目标 `OCIRegistry`,认证经 `RegistryResolver.headers` 给 Basic 头
  (另一条路是 auth_stream,那要再实现一个 streaming 服务,而 Basic 已经够说清楚)。
  实测:`cri-transfer-test/app:v2` 推到 Harbor,OCI manifest / 3.4 MB / 标签正确。
  ⚠️ **这里有第三个"包名即契约"的坑,而且更隐蔽:**
  `Any.Pack()` 写的是 `type.googleapis.com/<全名>`,而 **containerd 的 typeurl 按裸 proto
  全名注册和查找**(`FullName()`)。带前缀 → `ResolveType` 查不到 → 消息按自身反序列化而不是
  按它代表的东西 → 报 **"method Transfer not implemented for A to B"**,读起来像功能没实现。
  必须手工构造 `Any(type_url=msg.DESCRIPTOR.full_name, value=msg.SerializeToString())`。
  **判据:用 `ctr images push` 推同一个镜像**(走同一个服务)—— 1.4 秒成功,
  服务端与请求端的责任立刻分清。

🔴 **两条踩得最狠的坑,都不是逻辑错:**
1. **最小 proto 可以少字段少调用,但不能改包名。** gRPC 按 `包.服务` 路由,
   我给三个新服务用了自家包名,containerd 回 `unknown service` —— 它明明实现得好好的。
   `tasks.proto`/`snapshots.proto` 一直是对的,新加的三个一开始不是。
2. **server-streaming 在 eventlet 下必挂。** gRPC 内核在原生线程上发完成信号,
   而要唤醒的等待者是只有 hub 能跑的绿线程。实测:同一个 commit 在普通解释器里 0.2s,
   unary 调用在 eventlet 下正常,**流式读挂到连 `eventlet.Timeout` 都打不断**,
   `tpool` 也救不了(池里的原生线程拿的仍是被 patch 的原语)。
   症状是 **compute 心跳停了、调度器把整台机器判成 down**,而报错只说"主机没上线"。
   现在 commit/push 整体在子进程里跑(参数走 stdin,免得 registry 密码出现在 `ps` 里)。

#### 4.3.1b 方法缺口的最终账目(2026-08-30)

补齐后,**DockerDriver 有而 CriDriver 没有的只剩 4 个,且基类默认值都是对的**:
`get_available_nodes`(=本机)、`get_total_disk_for_container`(psutil 读 `/`)、
`get_host_default_base_size`(None)、`node_support_disk_quota`(False,见下)。

**本轮补的:**
- 🔴 **`sample_counters`** —— 之前落基类返回 `{}`,**计量链路对 CRI 容器一个数都拿不到**,
  而且不报错。这是最危险的一类:计费照跑、报告为空、没有任何东西说话。
  现用 `ListContainerStats` + `ListPodSandboxStats` **两次调用覆盖整台机**
  (网络只在 sandbox 级有,容器级消息根本没有网络字段)。
  实测:CPU 92.7 ms / 内存 962 KB / eth0 rx 746 · tx 2564。
  ⚠️ 两个字段**故意留空而不是编**:`system_ns`(CRI 只报容器烧了多少,没有全机口径)、
  `pids`(CRI 的容器统计里没有)。空表示"没有",除以一个编出来的数比没有更糟。
- `delete_image` —— 交给运行时;还被容器占用的镜像由运行时拒绝,不在这里另立规矩。
- **五个没有对应物的路径改为诚实拒绝**(原先落基类 `NotImplementedError` → 租户看到 500):
  `create_image`/`upload_image_data`/`delete_committed_image`(commit 到 glance 那条路,
  指路"提交到带 registry 的名字")、`create_network`/`delete_network`
  (CNI 在 sandbox 启动时给接口,这里没有可预先创建的东西,指路 neutron)。

**🔴 `node_support_disk_quota` 保持 False,这是结构性的不是没做:**
containerd 的 **overlayfs 快照器完全没有配额能力**(只有 `upperdir` 标签;只有 devmapper
的 thin device 有大小)。而且测试床 `/var/lib/containerd` 在 ext4 上、无 `prjquota` 挂载选项。
zun 现有行为已经诚实:传了 `disk` 就明确拒绝、没传就忽略默认值。
⚠️ **对 DaaS 无影响** —— DaaS 的 `_LIMITS` 只映射 `PidsLimit`/`BlkioWeight`,从不发 `disk`。

**结论:就 DaaS 网关这条路而言,CriDriver 已无已知功能缺口**(run/exec/logs/cp/commit+push/
安全组/计量/可写层计费/stop-start 保层全部实测通过);剩余差异都在 zun 原生 API 上,
且都已从 500 改成能读懂的拒绝。

#### 4.3.1c CriDriver + gVisor 实测(2026-08-30,测试床三台)

**结论:能跑,全功能通过。** 容器内核 `4.19.0-gvisor`;run / exec / `docker cp` 双向
(1 MiB md5 一致)/ **stop-start 保住可写层** / commit(快照 diff 出正确 manifest)/
计量(CPU 六秒 +6.49e9 ns ≈ 1.08 核、内存、网络 rx/tx、**可写层 1064960 字节**)全部实测通过。

**两个必须的配置,少一个就出错:**
1. 🔴 **`overlay2 = "none"`** —— 默认 `root:self` 把容器根文件系统的写入留在沙箱内,
   `stop/start` 丢数据、按可写层计费读到 0。设了之后可写层字节能正确读出。
2. **不要设 `systemd-cgroup`** —— 这套 containerd 的 runc/kata 都没启用它,
   zun 传下来的是 `/zun.slice/<uuid>/<id>` 这种文件系统路径,而 runsc 开了 systemd-cgroup
   会拒:`invalid systemd path`。跟着 runc/kata 走 cgroupfs 即可。

**注册方式**:照 kata 的样子放 `conf.d/55-runsc.toml`(**新增处理器,不动默认运行时**,
那几台还跑着 k8s 工作负载);zun 侧 `container_runtime = runsc`。
⚠️ `crictl info` 的 handlers 一直是空(kata 也一样),**别拿它判断注册成功**,
用 `containerd config dump | grep runtimes.runsc`。

**冷启动:在 zun 这条路上,两者差别被淹没了。**
gVisor 16.2–16.6 s vs kata 18.3–19.4 s(同一条 zun 路径、各 3 次)。
运行时本身的差距是 0.5 s vs 4.8 s(裸 docker 实测,见 D12),
但 zun 一次创建里还有调度、neutron 建端口、CNI、镜像检查、数据库写入 ——
**运行时只占其中一小段,换运行时省下的 4 秒被 16 秒的编排吃掉了大半。**
要提冷启动,该优化的是编排而不是运行时。

#### 几处语义不等价(不是实现细节)

- **pause 不释放任何东西**。链路:shim `Pause` → `Sandbox.PauseContainer` → agent
  `pause_container`(`src/agent/src/rpc.rs:972`)→ `LinuxContainer::pause`
  (`rustjail/src/container.rs:306`)→ **freezer cgroup**。⚠️ 冻结发生在
  **guest 内部**,宿主机毫不知情:VMM 照旧持有整块 guest RAM,Placement 的 claim
  一动不动。省下的只有 CPU 时间。**产品文案不能让它读起来像"暂停就不计费"。**
- ~~**stop/start 与 reboot 会丢掉可写层**~~ **已修(2026-08-30,marker 实测保住)**。
  CRI 仍不能重启已退出的容器,替身照旧在原沙箱里重建 —— 但在 create 与 start 之间,
  新旧两个可写层同时以同一条 overlay 链的 upperdir 形式存在于宿主机上,把旧的
  `cp -a` 进新的(连 whiteout 一起),语义即与 docker 的 stop/start 等价。kata 不改变
  这一点:guest 经 virtiofs 写的就是宿主机这个目录。可写层的位置问 snapshot 服务
  (`snapshots.proto`,与 tasks.proto 同一种最小声明、同一个 socket、同一个
  `containerd-namespace: k8s.io` 头)。**尽力而为**:移植失败退回
  原来的"从镜像重建",`REBUILT_REASON` 只在真丢了的时候出现。

  ⚠️ **2026-08-31 两处更正,都是换 erofs 时炸出来的**(见 4.3.1d):
  ① **可写层不一定是目录**。erofs 被要求限大小时,可写层是一个**定长文件系统镜像**,
     overlay 的 `upperdir={{ mount 0 }}/upper` 是**模板**,只有挂载活着时才被解析 ——
     而替换容器时两个快照都没挂载,于是 `cp -a` 跑成
     `cp -a {{ mount 0 }}/upper/. {{ mount 0 }}/upper` 失败,写的东西全丢。
     现在按形状分支:目录照旧 `cp -a`,镜像则**整份拷贝镜像文件**
     (containerd 的 mkfs 挂载处理器对已存在的镜像跳过格式化,所以拷过去就是全部);
     两边形状不同、或两个镜像大小不同,则**拒绝迁移**退回重建。
  ② **snapshotter 名不再读 `cri_snapshotter`**。那是 containerd 配置的第二份拷贝,
     一改一不改就静默漂移(换 erofs 时正好触发)。该选项默认改空 = **问运行时**
     (CRI `Status(verbose)` 的 `config.containerd.runtimes.<handler>.snapshotter`),
     显式设置仍然优先。
  **2026-12-27 两处补充**:①重建时用旧容器所用的镜像(按节点上的镜像 ID),可写层沿用旧的大小,不再问仓库;节点上真没有了才拉。
  之前每次都按标签去仓库查:标签被删或仓库不通就起不来;标签指向新镜像时会悄悄换成新镜像,写过的内容也丢了(大小变了搬不过去),
  测试床 04 上三种情况都重现过,改后都正常。胶囊成员不变,仍按拉取策略来。②部署上 zun-compute 必须能写 containerd 的快照目录
  (`<cri_root_dir>/io.containerd.snapshotter.v1.<名>`):生产 chart 把它只读挂载,搬运一直失败(`Read-only file system`),
  每次停止再启动都丢可写层;commit 的工作目录也在那下面。生产 12-27 已把 erofs 和 overlayfs
  两个快照目录都加成可写挂载(rev 210,镜像 `6f59f38e`),四台 worker 验收通过。
  **同日在生产 zun-worker4 验收时又查出两处(测试床的条件不同,没有暴露)**:
  ③**快照器按容器问,不按节点问**:`ContainerStatus(verbose)` 的 `info.snapshotter`。worker4 上 kata-qemu 是 erofs、
  kata-clh 和 kata-dragonball 是默认的 overlayfs,以前一律按 `container_runtime` 去找,后两种找不到快照,停止再启动就丢文件,commit 也一样。
  磁盘限额是否支持也改成按容器(胶囊成员按胶囊)的运行时回答:以前 CLH/Dragonball 接受 `disk` 却不生效,现在拒绝。
  ④**可写层大小取 4096 的整数倍**:开了 `disk_holds_image` 后大小是"磁盘减镜像",多半不是整块。XFS 上 `cp` 默认共享块(reflink),
  这种文件直接读写要按 4096 对齐,QEMU 报 `Image size is not a multiple of request alignment`,容器再也起不来;ext4 没有 reflink,所以测试床正常。
  已知限制:生产 CRI 路径上 CLH/Dragonball 的卷仍由节点挂载,Cinder 限速不生效(要等它们的存储也放进 VM)。
- **镜像内容与 commit 的两处修复(2026-12-27,portainer-test/openstack-test 在生产 worker4 发现)**:
  ①**拉取要带一个空的 `sandbox_config`**。生产的 containerd(`24c3b8d5b`,2026-10-29)在请求没有它时会忽略 `runtime_handler`,
  镜像解包到默认快照器,建容器时再补解包到 erofs,那条路径会丢删除标记:后面的层删掉的文件(`RUN rm`)在容器里又出现。
  新版(`e966729c6`,测试床)不看它,所以测试床一直正常。用生产那个二进制单独起一份对照过:不带→overlayfs,带→erofs 且标记都在。
  修复前已解包错的镜像要从节点上删掉重拉,快照不会自己改正。
  ②**commit 前先补齐基础镜像的层**。containerd 见到某层的快照已存在(别的镜像内容相同)就不下载该层,容器能跑,推送新镜像时才报
  `content digest … not found`。现在先查,缺了就按清单摘要从租户自己的仓库取回(只取不解包),再提交。
  另外 commit 到已在用的名字改为移动该名字(与 docker 一致),以前报 `already exists`,推送失败后重试必然失败。
  ③**CRI 的 commit 返回镜像 ID,并保留容器的启动配置**:以前返回名字,网关把 `名字:1` 按冒号切开,podman 收到 `1` 当 ID,报
  `decoding stream`(rc=125,镜像其实已推上去)。现在返回 `{'Id': 清单摘要}`;新镜像带上容器的 Cmd/Entrypoint/Env/WorkingDir/User 和创建时间,
  与 dockerd 一致。每次 commit 的摘要因此都不同,网关据此判断新内容是否已推到。标签和声明的端口同样保留。
  ④**Docker 驱动不再把挂载路径登记成容器的 `Volumes`**:以前创建时除了 `HostConfig.Binds` 还传了 `volumes`,其中有 Zun 自己挂的
  `/etc/resolv.conf`。commit 时 dockerd 把它们写成镜像的卷,而 containerd 按镜像卷处理时要求源是目录,于是从 Docker 节点 commit 的镜像
  在 CRI 节点上必定起不来(`taking runtime copy of volume: source …/etc/resolv.conf is not directory`;生产 openstack-test 发现)。
  原生 `docker run -v` 也不登记。⚠️ 之前 commit 出来的镜像里已经有这个卷,仍会失败,要重新 commit。
- **`stats` 的 CPU 必须采两次**。运行时给的是累计纳秒计数器。BLOCK/NET I/O 运行时
  不记,报 `-/-` 而不是 0——0 读起来是"空闲",不是"没人量过"。

#### 4.3.1d 三个"接受了然后丢掉"的字段,和 per-container 磁盘配额(2026-08-31)

**判据统一是:要么兑现,要么明说做不到 —— 不许静默丢。** 本轮四件事同源。

**① rootfs 配额(erofs)。** 原判"CRI 上 per-container 配额结构性做不到"**只对发布版成立**:
overlayfs 无任何容量机制、devmapper 只有全节点统一的 `base_image_size`,而
**erofs 给每个活动快照建定长 ext4 镜像做可写层**、读
`containerd.io/snapshot/max-size` 标签 —— 但该标签与 `default_size` 都**只在 containerd main**,
生产是 v2.3.4,所以在实机上怎么找都找不到。

- `node_support_disk_quota()` 不靠 operator 声明,而是读 **CRI `Status(verbose)`** 里
  `config.containerd.runtimes.<handler>.snapshotter`,只有 `erofs` 算支持;
  **未知一律算不支持**(宁可明确拒绝)。调度器链路自动通(基类 `get_available_resources`
  本来就报 `disk_quota_supported`)。
- `container.disk`(GiB)→ 容器注解 `containerd.io/snapshot/max-size`(字节)。
- ⚠️ **containerd 的 CRI 层原先不把注解继承到容器快照**(沙箱快照继承,容器快照不继承),
  已提上游 **[containerd#14070](https://github.com/containerd/containerd/pull/14070)**。
  上游未做的原因:`rootfs_size_in_bytes` **只存在于 `WindowsContainerResources`**,
  Linux 侧 CRI API 没有对应字段,只能走注解。
- 实测(测试床三台,kata guest):`--disk 3` 的容器在 2.9 GB 处 `No space left on device`,
  不指定的取 `default_disk` 在 9.7 GB 处停;宿主根盘不受影响。

**② `hostname`。** DockerDriver 早已实现,**CriDriver 的 `PodSandboxConfig.hostname` 一直空着**
(CRI proto 里有这个字段)。实测:容器要 `probe-host`,里面叫 `9f658c037160`。已设。

**③ `entrypoint`。** 同上,`driver.py` 里原本只有一行 `TODO(hongbin)`。
CRI 的 `ContainerConfig.command` 就是入口、`args` 是参数 —— 与 docker 同一个划分、
不同的名字;**`command` 留空才是"用镜像自带的入口"**,所以只在被要求覆盖时才设。
实测:`--entrypoint /bin/echo` 原本零输出且退出码 0。

**④ `user` —— 这个字段 zun 容器 API 从来没有过**(只有 capsule 的
`securityContext.runAsUser`,存在 healthcheck 列)。补成正式字段,**微版本 1.50**:

- 按 docker 原样保存(`uid` / `uid:gid` / `name` / `name:group`)——
  名字只有镜像能解析,在这里拆开就是替镜像做决定;
- **DockerDriver** 透传;**CriDriver** 拆到 CRI 的三个字段
  (`run_as_user` / `run_as_group` / `run_as_username`);
- ⚠️ **CRI 没有 `run_as_groupname`** → **用名字给的组明确拒绝**。
  静默丢掉会让容器进了一个它没要的组,写出的文件本该同组的人反而读不到。
- 留空时镜像自带的 `USER` 仍然说了算;传空字符串会把它覆盖成 root,那不是"未设置"的含义。
- 🔴 **一个新字段要改三处**:`zun` → **`python-zunclient` 的 `CREATION_ATTRIBUTES` 白名单**
  → 调用方。漏了中间那处,请求**在客户端就被挡下、根本到不了 API**,
  症状是 `InvalidAttribute: Key must be in name,image,...`,读起来完全像后端不支持。

**⚠️ 上线顺序(踩过):加列的迁移必须先于新代码。** 反过来做,新代码启动即查不存在的列,
`zun-compute` 崩在 `SystemExit: 1` —— 而 **pod 显示 Running、重启 0 次、
`rollout status` 报成功**,只有"容器永远停在 Creating、没有 host"这一个症状。
`rollout status` 成功不等于服务在工作。

#### 4.3.1e 三种"限制"的最终账目(2026-08-31/09-01)

CRI 的 `LinuxContainerResources` **只有 cpu / memory / swap**,再无别的。
所以 pids、blkio 都不能经 CRI 表达 —— 但**三者的结论不一样**,不能一概而论。

| 限制 | 结论 | 为什么 |
|---|---|---|
| **swap** | ✅ **已实现** | CRI 有 `memory_swap_limit_in_bytes`,本驱动原先无条件写成 `= memory`(等于关 swap)、不读 `container.swap`。已改为发**总量**(memory+swap,与 docker 同一口径),`-1` 透传 |
| **pids_limit** | ❌ **明确拒绝,且这是终态** | CRI 无字段;containerd 从不从 CRI 设 OCI `Resources.Pids`;唯一逃生口 `unified` **kata-agent 的 cgroup 管理器根本不读**(两套管理器都不读)。⚠️ **更重要的是不需要**:VM 运行时下 guest 的 PID 空间是它自己的,fork bomb 耗尽的是租户自己的 guest(内存固定、vCPU 有 quota),**邻居不受影响** —— 这是自伤限制,不是保护边界 |
| **blkio_weight / device_*_bps/iops** | ✅ **已实现,写在宿主机** | 容器的读写**经 VMM 落到节点的盘**,那才是共享资源;限在 guest 里只是限住它对自己虚拟盘的看法。写在沙箱自己的宿主 cgroup 上(VMM 就在里面) |

**宿主侧 IO 限制的三个实测细节**(都不能靠猜):

1. 🔴 **containerd 建父 cgroup 时只启用它自己要用的控制器**(`cpuset cpu`),
   所以沙箱 cgroup 里**只有 `io.pressure`,没有 `io.max`/`io.weight`**。
   要先沿父链把 `io` 写进 `cgroup.subtree_control` —— **对已经跑着 VMM 的叶子也生效**,
   实测写完文件立刻出现且可写。
2. 🔴 **设备必须是整盘,不能是分区**。`253:2`(vda2)写进 `io.max` **不报错但匹配不到任何 bio**;
   `253:0`(vda)才读得回来。DockerDriver 的 docstring 里早就写着这条,现在两个驱动一致。
3. `blkio_weight` 是 docker 的 10..1000,`io.weight` 是 1..10000,**用 runc 的换算公式**
   (`1 + (w-10)*9999/990`),两个驱动上同一个数字含义相同。

**cgroup 路径公式**(用新建沙箱验的):`<cgroup_parent>/kata_<sandbox-id>`——
`kata_` 前缀来自 kata 自己(`resCtrl.RenameCgroupPath`,它管的控制器就用这个名字标出来);
runc 形态则是 `<cgroup_parent>/<sandbox-id>`,两种都找。

**拒绝点在 compute manager**,紧挨 disk 配额那条检查:节点做不到就在**调用方还在听的时候**
拒绝;过了那里 create 是 cast,拒绝只进日志。驱动经基类新增的
`unenforceable_limits()` 声明自己做不到什么,**默认是"什么都能应用"**,DockerDriver 不受影响。
到了下发这一步再失败就**直接抛错**——拒绝已经做过了,此时失败就等于"接受了然后丢掉"。

**实测**(三台一致):`blkio_weight=500` → `io.weight default 4950`;
`device_read_bps=10485760 device_write_bps=5242880` →
`io.max = 253:0 rbps=10485760 wbps=5242880 riops=max wiops=max`;
`blkio_weight=1000` → `io.weight default 10000`。

⚠️ **粒度是沙箱级**:限的是整个 VM 的 IO。对 zun"一个 capsule 一个 VM"正好,
多容器 capsule 上这几个值取自沙箱的那个主体。

#### 4.3.1f restart_policy:CRI 没有,zun 自己管(2026-09-01)

**原状**:`--restart always` 到了记录里就没人读 —— 只有 DockerDriver 实现(交给 dockerd),
CriDriver 一个字都不读。CRI 节点上容器死了就死了,租户没有任何提示,而 DaaS 是发这个字段的。
CRI 本身没有重启策略:k8s 是 **kubelet** 在外面盯着状态重建,所以这里也得 zun 自己盯。

**判据放在哪 —— 第一版做错了。** 我先写成"状态同步时,上一轮记录是 RUNNING、这一轮运行时报 EXITED,
即为自己死的"。实测**一次都没触发**:`container_show` 走 `driver.show()` 后会
`container.save()`,**API 的 show 先于 sweep 看到退出并把 STOPPED 写进库**,sweep 加载记录时
"上一轮"已经是 STOPPED。DaaS 持续 inspect,这条路在生产上永远先到。
⇒ **不能依赖"是谁先观察到";主人的意图要在 stop 发生的地方记下来。**

**定稿**:
- `stop()` 把 `status_detail` 记成 `STOPPED_BY_OWNER`(`'stopped'`);`_record_exit` 不覆盖
  已有标记(否则 SIGKILL 的 137 会把主人的 stop 记成一次崩溃);容器再次 RUNNING 时清掉。
- sweep 里:`status == STOPPED` 且 `status_detail` 以 `exit:` 开头 = **死的**,按策略处理;
  带 `stopped` 标记的永不复活。与观察顺序无关,幂等。
- 决定在**与 stop 路径同一把锁**下、对记录**重新读一次**后做:库里若已是主人标记、
  `task_state` 在飞、DELETING/DELETED、或主人自己已经 start 成 RUNNING —— 主人先到,不动。
- `always` 与 `unless-stopped` 在这里是同一个策略(二者只在 daemon 重启时有差别,本驱动无此事)。
  `on-failure` 只重启非零退出,`MaximumRetryCount` 用完即止(0=不封顶),计数复用探针重启那份
  `k8s_probe_state.restarts`;**退出码读不到的不重启**(对一个问不到的运行时循环重启更糟)。
  用完重试**在记录上说一次**(`status_reason`),不每轮刷日志。
- **重启动作分两条路**:capsule 成员走探针用的 `_restart_container`;**普通容器走 start 路径的
  `_restart_exited`** —— 🔴 第一版用了前者,炸出 `failed to find sandbox id`:普通容器的
  `container_id` 是**容器** id 不是沙箱 id,得按 OWNER_LABEL 找沙箱。`_restart_exited` 还会
  **把可写层带过去**,这与 docker 的重启语义一致(docker 重启也保留可写层)。
- 节奏 = sync 周期(60s)一次,这就是全部的退避。

**实测**(node-04,期间持续 show 模拟 DaaS):`always` + `exit 1` → 5 个周期重启 5 次、
attempt 到 5、每次"with its writable layer carried over";`on-failure:1` + `exit 3` → 重启 1 次
后停,记录 `used all 1 of its retries`;`on-failure` + `exit 0` → 不重启;`always` + 用户 stop →
`status_detail=stopped`,不复活。

#### 4.3.1g cpu_policy=dedicated 明确拒绝;securityContext 两驱动对齐(2026-09-01)

**`cpu_policy=dedicated`:不是 CriDriver 缺口,两个驱动上都从没工作过,坏在驱动之前。**
实测 `cpu=2 dedicated` → claim 阶段 `KeyError: 'cpuset'`,容器卡 Creating、无任何提示。四处独立缺陷:

1. 只有 **`CpusetFilter`** 会往 `limits` 里放 `cpuset`,而它**不在默认 `enabled_filters`**。
2. NUMA 拓扑**按 `lscpu` 的 socket 分组**(`os_capability_linux.get_cpu_numa_info`),KVM 客户机
   "一 socket 一 vCPU"→ node-04 采到 16 个 socket、1 个内存节点,zip 后**只剩一个节点、cpuset={0}**。
3. 两处类型错(已复现):`claims.py:118 set(numa_node.id)` 对 int;`tracker.py:482 int(cpuset_mems)` 对 set。
4. DockerDriver 把 Python `set` 直接交给 docker-py —— 生产 pod 实测 `TypeError: Object of type set
   is not JSON serializable`。

另有产品语义:启用 `CpusetFilter` 后,`enable_cpu_pinning=True` 的主机**拒绝所有 `shared` 容器**
(上游把绑核主机当独占池),与"租户视角一台弹性机器"相悖,DaaS 也从不发 cpu_policy。
**决定:在 API 层明确拒绝 `dedicated`**(`containers.py` create 抛 `InvalidValue`,调用方还在听),
update schema 本就不含 cpu_policy。要真做,四处都得修,外加独占池语义要不要 —— 另立项。

**`securityContext`:唯一一处方向反过来的差异,已对齐。** capsule 的 `securityContext`
(`runAsUser`/`runAsGroup`/`fsGroup`/`readOnlyRootFilesystem`/`allowPrivilegeEscalation`/
`capabilities`/`seccompProfile`)原本**只有 CriDriver 实现,DockerDriver 一字不读** ——
同一个 pod spec 落到 docker 节点上以 root、可写根、全能力运行,静默。丢的是**收紧**,最危险的一类。
读法抽到基类 `driver.security_context_of()`,DockerDriver 的 `_apply_security_context()`
逐字段照 `_linux_security_context()` 翻成 docker 参数(`user`/`group_add`/`read_only`/
`security_opt`/`cap_add`+`cap_drop`,`allowed_capabilities` 白名单同样在驱动层再挡一次)。
docker-py 7.1 五个参数名在生产 pod 里验过。⚠️ 生产镜像未重打,这条要随下次 zun 发版上线。

#### 4.3.1h exposed_ports 改为纯声明(2026-09-01)

**上游语义**(api-ref 原文):"Zun will create a security group with a set of rules to open the
ports … and associate the security group to the container"。只有 DockerDriver 实现了:每个带
`exposed_ports` 的容器**新建一个 SG**、每端口一条 `ingress 0.0.0.0/0`(只有 IPv4),删除时删
`security_groups[0]`;CriDriver 一字不读——同一个请求在两种节点上是两个意思。

**为什么不补 CriDriver 而是改契约**:上游这个语义在这个云上没有位置——
- docker 的 `--expose` **本来就只是声明**(`moby/daemon/container_operations.go:116-165`:
  `ExposedPorts` 只进 `OptionExposedPorts`,桥驱动零处消费;`-p`/`-P` 才进 `OptionPortMapping`)。
  租户视角的"机器"上,发布走 DaaS 的 FIP 端口转发,可达性由 `security_groups` 决定。
- 每容器一个 SG 对象踩在最贵的轴上:SG 对象建删触发全云 northd 全量 lflow 重算
  (`northd/en-sync-sb.c:170-173`,上游 main 至今如此),而容器建删是最高频事件。
- 租户默认配额 `secgroups=10`:第 9 个 `--expose` 容器就 OverQuota。
- 生产零个 `zun-*` SG:DaaS 与 kubezun 都不发这个字段,没有存量。

**改法全是删代码**:DockerDriver `_process_exposed_ports` → `_declare_exposed_ports`,只保留
`kwargs['ports']`(docker 自己的声明,节点上 `docker inspect` 可见);删除路径不再碰 SG
(否则删的会是租户后来 `add_security_group` 加上的组);`neutron.py:expose_ports()` 删;
schema 里 `security_groups` 与 `exposed_ports` 的互斥解除(互斥只因自动 SG 会和显式 SG 打架);
api-ref 两处描述改为声明语义;python-zunclient `--expose-port` 文案同步、与 `--security-group`
不再互斥。CriDriver 原样"存起来、show 里回显",即为正确实现。
⚠️ 实测时发现**视图从来没导出过 `exposed_ports`**(上游 1.24 收下就没回显过),
**1.51** 把它加进容器响应——声明语义的另一半。

#### 4.3.1i 释放 docker 网络必须是"最后一台主机"才做(2026-09-01 生产事故)

DockerDriver 的 `_release_networks_left_unused` 在本节点最后一个容器离开时删掉节点上的 docker
网络(好让 kuryr 释放 IPAM 子网池,否则孤儿池累积到 kuryr 拒绝建网)。**但 kuryr 的子网池
`kuryrPool-<cidr>` 是全云一个 neutron 对象,三台节点的 docker 网络共用它**:一台释放 = 池被删,
其它两台的 docker 网络仍持有死掉的池 id,此后那两台上**每一次容器 start 都失败**
(`IpamDriver.RequestAddress: No subnetpools with {'id': …} is found`),直到手工删掉它们的
docker 网络让 kuryr 重建。2026-09-01 生产三台里两台同时中招(container1 持 `449d8673`、
container2 持 `d6a2adaa`,都已不存在;container3 刚重建拿到 `31ed2e55`)。
修法:释放前查 `ZunNetwork` 表,**别的主机还有该 neutron 网络的行就不删**(只删本机的行)。
节点范围的决定不能删全云范围的资源——同一条教训见 kubezun §7.7.5c。
清理悬空网络:节点上 `docker network rm <neutron-net-id>`(须无容器挂着;kata 容器卡死时
`docker rm -f` 会超时,先 `service disable` 该节点)。

**同日第二刀:回收改成周期对账。** 释放原本只在"本节点最后一个容器删除"那一刻发生,删除半途失败、或
neutron 网络被租户删掉时节点上的 docker 网络正好空着,包装就永远留下(container2 上两个 compose 网络的
包装比它们的 neutron 网络多活了两天,各持一个池)。现在 compute 每 `reclaim_stale_networks_interval`
(默认 900s)扫一遍本机记录的 `ZunNetwork` 行,用删除路径同一套判据;并且 **neutron 网络已不存在的,
不管别的主机还包不包着都删**(全是垃圾)。neutron 问不到 = 不删。

**2026-12-25:判据一律用服务身份问。** 原来用删容器那个租户的上下文:① `ZunNetwork` 只列得出本项目的行,
共享网络上别的项目在别的主机还包着也看不到,会照删,又回到上面那次事故;② 租户删完容器马上删 trust 时
(qinling 删函数就是这样),去 neutron 问网络还在不在得到 401,按"问不到"处理,包装和子网池要等下一次
周期对账。现在 `_release_networks_left_unused` 自己取 `get_admin_context(all_projects=True)`(不带
`all_projects` 时 `_add_project_filters` 会按 `user_id IS NULL` 过滤,一行都列不出来)。

#### 4.3.1j 半接线检测:started 必须真的接了线(2026-09-02)

生产事故形态:挣扎中的节点上容器"起来了",docker 说 running、neutron 端口 ACTIVE、SB binding up,
**唯独宿主机上没有那个端口的 tap 接口**——所有状态都在说谎,包全进黑洞,追了两小时。
不说谎的证人是宿主网络命名空间里的接口本身,而 zun-compute(hostNetwork)看得到。

- **start 时**:`_assert_wired` 等 `('tap'+port_id)[:14]`(kuryr 的命名,NIC_NAME_LEN=14)出现,
  超时(`[docker] verify_wiring_timeout`,10s)即停容器、报 `never wired: no host interface …`。
- **运行期**:状态同步循环里 `_watch_wiring`,**连续两轮**缺失才把真话写进 `status_reason` 并记 ERROR
  (保持 Running——docker 对进程没说错,错的是网络)。恢复即清零。
- `[docker] verify_wiring=false` 可关;前提是 zun-compute 共享宿主网络命名空间(chart 就是这么部的)。

### 4.3.2 越过 CRI 那一层:什么时候可以,怎么做

**定案:只对"CRI 之外别无他处"的调用越界。**CRI 服务得了的,一律走 CRI。

containerd 的 task 服务在**同一个 socket** 上,kata 的 shim v2 实实在在实现了
Pause/Resume(`containerd-shim-v2/service.go:709`/`:750`)。所以驱动对一个运行时
说两种协议。

- `zun/criapi/tasks.proto` **不是** containerd 那份文件的拷贝:只声明需要的四个调用,
  字段号和服务名与上游一致——线格式要一致的就这些。照搬原文件会为了三个只装着
  container id 的请求,拖进 mounts/descriptors/metrics 一整棵类型树。
- ⚠️ **每个调用都要带 `containerd-namespace: k8s.io` 头**
  (`containerd/pkg/namespaces/grpc.go:27`)。不带,containerd 去默认命名空间找,
  对一个明明在跑的容器回"不存在"。

### 4.3.3 两次"服务两种形态"打断了 capsule

都在共享代码上,都只伤新建、不伤在跑的,所以**极易漏过**:

1. **周期状态同步遍历 `unit.containers`**,原生容器没有这个属性 → 抛异常。
   而**一次抛出结束整趟清扫**,于是那台节点上**所有 capsule 也不再被对账**。
   假定 capsule 的方法遇到 container 不是"跳过",是"把整件事拖下水"。
2. **预拉取用 `hasattr(driver, 'pull_image')` 当能力探针**。为 images API 加上
   这个方法,探针就自己翻转了:每个新 capsule 开始预拉它自己的沙箱镜像
   `kubernetes/pause`——那不是一个真镜像。**调用方依赖的能力必须被声明,不能从类
   的形状推断**(现为 `pulls_own_images`,且按对象自己的驱动读)。

### 4.3.4 验收方法:状态不变不是证据

⚠️ **没实现的动作照样回 202**——API 只负责受理,`NotImplementedError` 发生在
计算节点上,调用方看不到。首轮 22 项里有**三项通过却什么都没做**:`reboot` 的
终态和起始态都是 Running、`kill` 之后再没人看过那个容器、`network_detach` 之后
没人看过地址。

**当"成功"和"静默无操作"产生同一个状态时,判据必须去找动作发生过的证据。**

⚠️ **这个陷阱一共咬了四次,后三次都是判据本身写错:**

1. 三项通过却什么都没做(上面那三个)。
2. 用 `started_at` 判 reboot ——那个字段被策略从租户视图里剥掉了,`None -> None`
   把一个正常工作的 reboot 判成无操作。最后用 **marker 文件**才判准
   (顺带证明了重建会丢可写层)。
3. kill 之后等 `Running / Stopped / Exited` ——把 `Running` 也算进"可接受终态",
   于是 wait 在信号落地前就返回,后面每一步都跑在没人检查过的状态上,
   **一个正确的 rebuild 被判成坏的**。
4. ⚠️ **有一轮失败的检查,后面两轮原样重跑全过,中间什么都没改**。这套测试有真实的
   偶发性,**单独一轮全绿不算证据**。查偶发之前,先确认自己看的是不是同一个东西。

**判据错的时候,失败和通过一样没有信息量。**

### 4.3.5 契约测试

按 **zun-ui 实际调用的 19 个容器方法**(`zun_ui/api/client.py`)打,不是 api-ref
的 28 个端点。凭据用租户 **application credential**——admin 令牌会让 `list` 这项
失去意义(Zun 的 DB 层把 admin 上下文当成跨所有项目)。

⚠️ `containers_view.py:64-66` 按 `container:get_one:<字段>` 策略**逐字段剥离**,
所以 api-ref 的响应字段表是 **admin 视图**;租户看不到 `host`/`privileged`
是上游行为。images/hosts 端点的 403 同理(`RULE_ADMIN_API`)。

### 4.4 交互式 exec 的部署形态(已实现)

CRI 的 `Exec` RPC 返回运行时自己流式服务器的 URL,那个服务器**已经**说 kubectl
要的协议(`v4.channel.k8s.io`,五通道:stdin/stdout/stderr/error/resize)。

⚠️ **它监听 `127.0.0.1:随机端口` 且自身无认证**——URL 里的一次性 token 就是全部
凭据。所以**不暴露它**:`zun-wsproxy` 跑在每台计算节点上(它本来就是独立服务),
能到达 loopback,对外只给 token 认证的 websocket。

否决了"让 containerd 对管理网监听":等于每节点开一个无认证的容器入口,绕过 Zun
的 policy,共节点形态不可接受。

⚠️ **CRI 没有 resize RPC**——终端尺寸走流内第五通道,纯字节搬运的 proxy 免费带上。

### 4.5 与官方上游的合并记录

- **2026-08-22**:合入 `e79265e8..c1a74da1`(12 个提交),唯一冲突在 `tests/unit/api/base.py`,取上游版。
- **2026-09-01**:合入 `c1a74da1..09834b79`(44 个提交,hacking 清理 / pecan `_route(args, request)`
  签名 / bindep / tox),零冲突。⚠️ **其中 `2e5a7257 Replace deprecated remotable_classmethod`
  在合并后被 revert**(`f8895ee0`):它把 `@remotable_classmethod` 换成 `@classmethod` + `@remotable`,
  这要求 oslo.versionedobjects 的 `remotable` 认得 classmethod;**stable/2026.1 栈的 o.vo 3.9.0 不认**
  (包装器无条件取 `self._context`,在类上是 `AttributeError: type object 'Capsule' has no attribute
  '_context'`),实测 api 套件 302→209、objects 135→51。`remotable_classmethod` 在 3.9.0 里仍存在,
  只是 deprecated。**o.vo 升到认 classmethod 的版本后,把这个 revert 再 revert 掉即可**;
  在那之前每次合上游都要留意别把它带回来。
- **之后**:2026-10-07、10-12、12-05 各合过一次,基点到 `308fad07`。

### 4.6 运行时档位与 pod 级 cgroup(2026-09-04,gVisor 兼容实测定案)

在测试床验证 gVisor(runsc release-20260817.0,containerd 2.4.0-beta)全链路,
**结论:兼容**——创建/调度(runtimeClassName→capsule.runtime→handler)、OVN 网络
(podIP 不变式、DNS、TCP 双向)、ExecSync、logs、stats(CPU/内存/网络计数)、
重启机制全部实测通过。这次实测同时捞出四个**与 runtime 无关**的存量 bug,均已修:

1. **restart_policy 对 capsule 成员从未生效**(`619a3576`):`_restart_on_exit` 的
   fresh 读用了 `objects.Container.get_by_uuid`,它按 `TYPE_CONTAINER` 过滤,
   capsule 成员是 `TYPE_CAPSULE_CONTAINER` → 永远 `ContainerNotFound` → 每趟静默
   False。**测试当年正是 mock 了这个错误调用才全绿**;现在 mock any-type getter,
   typed getter 设为必炸,回归即红(突变验证 7 红)。
2. **pod 级 cgroup 没人写**(`109163fc` + `823dbf5a`):K8s 里 pod 总限额由 kubelet
   在调运行时**之前**写进 pod cgroup;本链路无 kubelet,该 cgroup 全是 `max`。
   对 gVisor 是致命的:所有容器进程都在 sentry 一个宿主进程里,per-container
   cgroup 是空的,pod cgroup 是限额唯一能咬住的地方——实测 1C/256Mi 的 capsule,
   sentry 按宿主 16C/31G 定容,512MB 分配跑通、4 忙循环烧 4 核。现在 driver 兼任
   kubelet:建沙箱前按成员限额之和(kubelet 同款算法,单成员无限额则该项整体放开)
   预建 pod cgroup 并写 `cpu.max`/`memory.max`/`memory.swap.max=0`,写不进则拒绝
   创建(fail-closed)。**只对 `cri_pod_cgroup_runtimes`(默认 runc,runsc)生效**
   ——kata 在 guest 里执行限额,宿主按成员和截断会饿死 VMM(kubelet 靠
   RuntimeClass overhead 解决,我们没有这个来源)。同时 sandbox 配置补了
   `LinuxPodSandboxConfig.resources`(kubelet 本来就填的字段),kata 的 VM 定容
   注解(`io.kubernetes.cri.sandbox-*`)因此就位;⚠️ **runsc 不读这组注解**,
   它读自己 boot 进的 cgroup——所以 cgroup 必须先于沙箱存在,顺序即语义。
   实测修后:sentry 自视 256Mi/2C,4 忙循环被压在恰好 1.0 CPU(内核 throttle)。
3. **沙箱本体死亡 = 永久卡死**(`94665a44` + 两个跟进):pod cgroup 落地后,超限
   分配会让内核把整个 sentry OOM 杀掉(VMM 崩溃同形);死沙箱拒绝 CreateContainer,
   重启机制每趟撞同一堵墙。现在 sweep 重启前先问沙箱(`PodSandboxStatus`),
   NOTREADY/不存在都算死 → **整 capsule 原位重建**:Neutron port 属于 capsule 不属于
   沙箱,`create_or_update_port` 按 id 复绑,**IP 跨沙箱死亡保持不变**(实测);
   init 容器照 kubelet 语义重跑;全员重启计数 +1。跟进修了两处只有实跑才暴露的坑:
   sweep 的周期 context 无项目,SG 解析查 `tenant_id=None` 报"安全组不存在"
   (重建改用 capsule 属主身份的 context);重建构造的网络请求缺
   `preserve_on_delete` 硬键(从 capsule.addresses 原值回读)。
4. **"runtime 不认识就跳过"遮蔽重启**:半途失败的重建会留下"记录已标死、运行时
   无尸体"的形态,sweep 的保守守卫连重启判定一起跳过,capsule 带着 always 永远
   Stopped。已标死(status_detail 带 `exit:`)的记录即使无尸体也进重启判定,
   锁内 fresh 读保留全部安全检查;未标死的(创建中/运行时恢复中)照旧不动。

**gVisor 的限额语义与 kubelet+runsc 对齐后仍有一点档位差**:内存超限杀的是整个
sentry(pod 死 → 自动重建,分钟级),不是像 runc 那样只杀超限进程(容器级 cgroup
先咬住,pod 活着)。这是 gVisor 结构使然,kubelet 下同样如此,不是我们的缺口。
kubezun 侧配套(`42b5b02`):`PhaseOf` 学会看 restartPolicy——Stopped + Always
不再进 Failed 终态(终态是单行道,capsule 在下面复活了 K8s 也永远报死);
OnFailure 非零退出同理,Never 保持原判。

另:ExecSync 一个已知尖角——exec 的命令若留下持有 stdout 的后台进程,该 ExecSync
永不返回,会占死 zun-compute 对该节点的 RPC 通道(504 compute-node-unresponsive),
直到进程退出。跨 runtime 皆然,列为待办(需要 ExecSync 带 timeout 或改走流式)。

### 4.7 创建失败的 capsule 会把沙箱和端口永远留在节点上(2026-09-08,`f6823d29`)

**怎么发现的**:三台测试床节点上有 15 个 Ready 沙箱,Zun 数据库里只有 6 个 capsule。
逐个 UUID 比对,9 个沙箱 Zun 查无此记录,却都是活着的 kata VM(qemu 进程在、
RSS 1.2–1.8 GB/台),**每个还占着一个 Neutron port 和一个 IP**。node-04 上 5 个全是
孤儿——调度器以为这台是空的。年龄 8 月 16 日到 9 月 2 日,不是一次事故,是稳定泄漏。

**泄漏链(每一环都有日志/代码实证,不是推理)**:
1. 创建在沙箱建好之后失败。`create_capsule` 先 `RunPodSandbox`(此时 port 已建、VM 已起),
   再逐个建成员容器;成员失败(那次是镜像路径的 `ImagesStub.PullImage`),沙箱已在。
2. `_fail_container(..., unset_host=True)` 把 `host` 抹成 None(上游 `bc8375bb`)。
3. API 删除走 `if capsule.host: RPC else: destroy rows`(上游 `69c311a1`):无 host
   就**直接删库,从不通知任何计算节点**;`container` 表无 `deleted` 列,硬删,事后无痕。
   删端口在驱动路径里,自然也没做——这就是端口和沙箱同时留下的原因。
4. 三道兜底网各漏一半:`reclaim_orphan_containers` 默认 `docker_only`,CRI 沙箱不扫;
   `reclaim_orphan_ports` 只收 `DOWN` 的端口,而孤儿沙箱活着端口就一直 `ACTIVE`;
   kubezun 的 `sweepOrphans` 拿 Zun 记录比 pod——**记录没了它看不见**。
   ⚠️ 更深一层:就算把清扫开到 `all` 也收不到——`create_capsule` 建沙箱时**从不打
   owner 标签**(只有 Container API 路径打),而 `reap_orphans` 对无标签的沙箱一律当
   kubelet 的不碰。三道网的盲区正好重叠在同一个洞上。

**定案**(`f6823d29`,四处一起改才成立):
- `create_capsule` 失败时自己收尾:先拆沙箱、再删端口,两步各自独立(一步失败不
  拖累另一步),且都不许替换原始异常——租户要读的是创建为什么失败;收掉的引用
  从对象上清空,存成 ERROR 的行不再指向已不存在的东西。**这是主修,从源头断掉。**
- `_create_pod_sandbox` 给每个沙箱打 `io.zun.container.uuid` 标签(capsule 路径补齐)。
- `reclaim_orphan_ports` 的 `known` 加上 `Capsule.list`——`Container.list` 只回
  `TYPE_CONTAINER` 行,和 9 月 4 日 restart_policy 那个 bug 是同一个坑;不补的话任何
  沙箱临时不在(重建中)超过 10 分钟的 capsule,端口会被当孤儿删掉。
- `reclaim_orphan_containers` 默认改 `all`。原来的 help 说"CRI 路径的权威在 kubezun,
  两个清扫会抢"——前提不成立:kubezun 只能清**有记录的** capsule,`reap_orphans` 只清
  **没记录的**带标签沙箱,集合不相交,抢不起来。这道网现在只管 zun-compute 在建沙箱
  与失败处理之间崩溃这类修不掉的情况。

**验证**:单测 258 绿,红检(把三处修复换回 HEAD)新用例 6/6 转红;测试床活体:
镜像拉不到的 pod → capsule Error、host=None → node-06 上**无该沙箱、Neutron 无该端口**
→ 删 pod 走无 host 分支,记录消失,节点与 Neutron 仍干净;正常 pod 的新沙箱带
owner 标签。清扫:在 node-04 埋一个带标签、无记录的诱饵沙箱,第一轮周期任务收掉
(`[k8s.io] reaped orphan 00000000-dead-beef-… (age 433s): 1 reaped, 0 too young,
0 failed`),同一轮对 6 个有记录的 capsule 沙箱一个没碰。
存量 19 个沙箱(9 活 + 10 死壳)与 9 个端口已手工清理。

**2026-12-17 补:Container API 建在 CRI 节点上的容器漏了同一处。** 上面只改了 `create_capsule`,`CriDriver.create`(Container API 容器,
每个一个沙箱)建好沙箱后拉镜像失败，照样把沙箱和端口留下：记录被删时 host 已清空，节点不知道;孤儿清扫约 14 分钟后收走沙箱，但不碰
Neutron 端口。测试床实测 3 个镜像被拒的创建留下 3 个端口(注销 DaaS 租户时网络删不掉才发现)。现在同样走 `_undo_create`;容器已建出来
再失败时，按 owner 标签找回沙箱 ID。生产当时没有 Zun 端口，无存量。

**2026-12-18 补:API 拒绝的 capsule 创建留下 Creating 记录。** `POST /capsules` 为了拿到 id 先写记录，再查网络、镜像、卷、
规格;后面任何一步报错(网络不存在回 404、模板非法回 400),记录都留在 Creating:没有 host,没有节点会处理它，只能手工删。
测试床上有一条从 11-04 留到 12-18(kubezun-dev 发现)。现在这些检查失败时把刚写的 capsule 和它的容器记录一起删掉再报错。
Container API 的 `POST /containers` 原本就会删，没有这个问题。上游同样有这个缺陷。

⚠️ 顺手记两条判据教训:① `crictl pods` 的 CREATED 列是多词("8 days ago"),按列号
切分必错,用 `-o json`;② `crictl rmp` 默认 2 秒超时对 kata 沙箱不够,报
`DeadlineExceeded` 不是删不掉,加 `--timeout 120s`。

### 4.8 一条 exec 冻住整个 zun-compute(2026-09-08,`0e433fed`/`e5d27e1d`/`cb16b3b6`)

**症状**:`kubectl exec pod -- sh -c "sleep 120 &"`。`sh` 立刻退出,但 `sleep` 继承了
exec 的 stdout 写端,运行时要等这根管子关闭才回 ExecSync——请求里的 `timeout` 管的是
杀命令,管不到这段等待。实测:这条 ExecSync 挂了整整 120 秒,而**同一时段 zun-compute
的日志一行都没有**——没有周期任务、没有心跳、没有别的请求(另一条 exec 60 秒后 504
`compute-node-unresponsive`,第三个 capsule 上的 exec 等了 53 秒才回)。

**根因有两层**,分别修:

1. **gRPC 调用阻塞在 C 里,eventlet hub 拿不回 CPU**。zun-compute 是 eventlet 进程,
   `runtime_stub.ExecSync()` 这种阻塞式 unary 调用在 `cygrpc` 的 `next_event()` 里
   等,整个 OS 线程停住,所有绿色线程一起停。这不只是 exec:**每一次慢的 CRI 调用
   都在冻进程**——PullImage 拉一个大镜像的几分钟里,这台节点心跳全停(`service_down_time`
   180 秒,拉够久就被判 down)。修法照 nova 对 libvirt 的做法:四个 unary stub
   (runtime/image/task/snapshot)包一层 `eventlet.tpool.Proxy`,调用跑在原生线程池,
   hub 继续转。commit 用的三个流式 stub(content/diff/ctrd_image)**不包**——Proxy 回来的
   是迭代器,每 next 一次又阻塞 hub,换个脸的同一个问题(Container API commit 路径,
   不在 capsule 主干,留待)。
2. **包了 tpool 之后当场死锁**(第一版 `0e433fed` 部署到 node-06 一分钟内服务无响应,
   py-spy:20 个 tpool 工作线程全部停在各自私有 hub 的 `hub.run` 里)。eventlet 的
   monkey patch 把 `threading` 模块的 Lock/Condition 换成绿色版,而 gRPC 用它们保护
   channel 状态(`cygrpc._ChannelState.condition`)。绿色锁只在**同一个 hub 的 greenlet 之间**
   成立;两个原生线程争同一把,输的一方要 switch 到另一个线程上的 greenlet——
   `greenlet.error: Cannot switch to a different thread`——然后永远等不到唤醒。
   压力实验坐实:40 个并发调用方经 tpool 打 720 次调用(含 ExecSync),monkey-patched
   状态下 60 秒**0 个完成**;把 `grpc._channel`/`grpc._utilities`/`cygrpc` 三个模块的
   `threading` 全局改绑回 `eventlet.patcher.original('threading')` 后 **2.0 秒全部完成**。
   gRPC 本来就不向 hub 让步(等待都在 C 里),绿色原语对它一无所用。落在
   `_grpc_on_native_threads()`,driver 导入时执行一次,单测钉住三个模块
   (`test_exec_hold.py::NativeThreadingTest`)。⚠️ 为什么 node-04/05 没死锁而 06 死锁:
   04 零 capsule、05 两个,并发量到不了争锁;06 六个 capsule 的探针+stats 一开就撞上。
   **"两台正常"不是"代码正常"的证据,得看最忙的那台。**

**第三层:让那条 exec 本身也有界。** ExecSync 加客户端 deadline = 命令 timeout +
`EXEC_REPLY_MARGIN`(15 秒),整体压在 `rpc_response_timeout`(60)以下,API 回的是原因不是
504。containerd 侧还有 `drain_exec_sync_io_timeout`(节点 drop-in
`70-exec-drain.toml` = 5s),运行时自己放弃等管子,回 "io is still held by other
processes",driver 把它翻成"命令已结束但它起的进程还占着输出,后台进程请重定向输出"。
⚠️ **这个 drain 对 kata 无效**——查过 3.31.0 源码:shim 的 `wait()` 对 exec 先
`<-execs.exitIOch` 再 `WaitProcess`(`containerd-shim-v2/wait.go:39`),**退出事件本身
就等 IO 关闭**,containerd 的 drain 根本轮不到。实测:runc 沙箱 15 秒回 drain 错误
(5 秒 drain + 10 秒 kill 等待);kata 沙箱一直沉默到子进程退出,由我们的 deadline 在
45 秒收口。所以 deadline 触发时的文案两种原因都点(命令超时 / 输出被占),并给出
重定向的办法——kata 档租户看到的就是这条。

**验证**(三台 `cb16b3b6` + drop-in):holder exec 45.4 秒回 400 带新文案;它挂着的时候
同节点另一个 capsule 的 exec **0.8 秒**回(修前 53–60 秒);node-05/06 每 60 秒 71 条
周期任务、零 greenlet 错误;控制组 `echo hi; sleep 2; echo done` 2.8 秒输出完整。

### 4.9 一个卡死的 shim 堵死整台节点的 CRI 通道(2026-09-14,`74a53df9`)

**怎么发现的**:测试床健康巡检。node-05/06 两台 VM 在 09:49 同时出现卡在
`kvm_async_pf_task_wait_schedule` 的 D 状态进程——客户机向 incus 宿主机要一页内存,
宿主机再没回"页已就绪"(内核 09:52 起报 hung task,10 秒复查 CPU 计数纹丝不动)。触发点
是两个经 Container API 新建的 kata-qemu 容器(`q3`/`qdef`,admin 身份,非本会话所建);
宿主机侧根因不在本仓库。node-05 上被卡住的恰是 zun-compute 主线程本身(判 down,不可
kill);node-06 上卡住的是 `q3` 的 shim 和另一个 capsule 共用 shim 里的一个线程。

**我们自己的缺陷在 node-06 暴露**:心跳正常、服务 `up`,但 111111/222222 四个 CoreDNS
capsule 的 exec/logs **全部 60 秒后 504**。py-spy:tpool 20 个工作线程里 **19 个卡在
`ListContainerStats`**、1 个卡在删除 `q3` 的 `StopPodSandbox`。`ListContainerStats` 是
节点级调用,containerd 挨个问 task,一个 task 不答整条不返回;kubezun 的指标抓取每轮
都发一条新的,**gRPC 不给就没有 deadline**,每条都带走一个线程,池满后所有 CRI 调用排队。
对照组坐实这是我们的问题不是 containerd 的:直接 crictl 问,**同节点 3 个健康 capsule
的 stats ~1 秒、exec 160 毫秒**,只有真坏的两个超时。§4.8 把调用挪上 tpool 保住了 hub,
却把"冻整个进程"换成了"心跳活着、CRI 全堵"——**更难从外面看出来**。

**修法**:四个 unary stub 外面再包一层 `_Bounded`,每个调用没传 `timeout` 就按类别补:
读(status/list/stats/images、containerd task Get、snapshot Mounts)`cri_read_timeout`
15 秒——读得频繁,短才不会在抓取周期里叠满池子;改动(run/stop/remove sandbox、
create/start/stop/remove container、update、task kill/pause)`cri_request_timeout`
120 秒(停沙箱、停容器 2026-12-14 起可以另设 `cri_stop_timeout`,见 §七),**与 kubelet `--runtime-request-timeout` 默认值一致**,`StopContainer`/`ExecSync`
再加上请求自带的 timeout(优雅期/命令时限);`PullImage` `cri_pull_timeout` 1800 秒;
两张表都没列的方法按 120 秒兜底——**漏列只会变长,不会变成无界**。调用方显式给的保留。

**验证**(故障现场未动,node-06 仍有卡死的 shim):部署后健康 capsule 的 exec **0.8 秒**
(修前 60 秒/504),logs 0.8 秒;与卡死 shim 同沙箱的那个 capsule exec 2.8 秒报错返回;
5 分钟观察窗每 30 秒采样 10 次:tpool 在途 CRI 调用 **6–9 个**(上限 20,修前 20/20 满),健康 capsule exec **740–822 毫秒**;在同一台节点上建/exec/删一个新 pod:
19 秒 Running、exec 0.8 秒、删除 30 秒,删后沙箱/端口/capsule 记录零残留。
单测 287 绿,红检新增 10 个用例在修前全红。

⚠️ 遗留(未做,有意):两个节点级统计(`measure_writable_layers`/`sample_counters`
的 `ListContainerStats`、`_sandbox_networks` 的 `ListPodSandboxStats`)仍是"一个坏沙箱 →
整台节点这一轮没有数据"。现在它们会在 15 秒后放手而不是永远挂着,但计费采样那一轮会
整台丢;要做到"坏沙箱只丢自己"需超时后退回逐容器 `ContainerStats`,这改变了
`test_sample_counters` 里"整台不答就一条不报"的既定语义,单独决定。

### 4.10 CNI 插件不能依赖宿主机上的 Python(2026-09-15,`427ea54a`)

**背景**:capsule 的网卡由 CNI 插件 `zun-cni` 接入 Neutron,插件由 containerd 在**宿主机**上执行。原插件
`zun.cni.cmd.cni` 是 Python console script:向 daemon 要 VIF(`/addNetwork`),自己转成 CNI 结果。测试床的
daemon 和 venv 都在宿主机上,所以一直能用;生产用 openstack-helm 部署,daemon 跑在容器里,镜像里的插件拷到
宿主机后 shebang 指向不存在的解释器——生产 capsule 从未能建成网络(此前还因 containerd 读 kubelet 的 CNI 目录,
沙箱落到 multus)。

**定案**:把"VIF → CNI 结果"挪进 daemon,宿主机只放一个转发器。
- daemon 新增 `/cni`:收同样的请求(`CNI_*` + `config_zun`),整次调用在 daemon 内完成,回 CNI 原生格式——ADD
  回结果、DEL 回空、VERSION 回 supportedVersions(不解析 CNI_ARGS,runtime 发 VERSION 时不带)、失败回带码的
  CNI 错误(端口激活超时保留 timeout 码;DEL 遇 ResourceNotReady 仍成功,同 `/delNetwork`)。转换函数抽成
  `vif_to_cni_result()`,Python 插件复用,旧端点不变。
- `tools/zun-cni-shim`:Go 标准库、静态;收集 `CNI_*` 与 stdin 配置转发到配置里 `zun_cni_daemon`(默认
  `http://127.0.0.1:9036`),打印回包;VERSION 本地答;daemon 不可达或回非 CNI 错误体时仍输出 CNI 错误并非零退出,
  **绝不空成功**(chart 旧脚本在找不到插件时会生成转发给 bridge 插件的替身——静默接到 Linux bridge)。

**验证**:单测 endpoint 11 个(修前 9 红,剩下 1 个钉住旧端点不变)、shim 8 个。测试床 node-04 用 shim 顶替
Python 插件跑租户 pod,ADD/DEL 均 `/cni 200`,port ACTIVE 绑本机、删除后 port/沙箱/br-int 接口清零,与 Python 插件
对照组一致。生产(zun-worker1~3,镜像 + chart + containerd drop-in,部署细节在平台文档
OpenStack-Helm-Deploy.md §14.2.10):5 个 kata-qemu capsule 分布三台,IP == port IP,9 向跨节点 ping 0%,
删除 15s 清零。

⚠️ 上生产才暴露、测试床暴露不了的两处(都因测试床 daemon 在宿主机上):① 插口经 privsep 调 **`ovs-vsctl`**
(`zun/network/linux_net.py`),zun 镜像原本没有——镜像 bindep 补 openvswitch-switch;② os-vif 拔 tap 用它自己的
privsep 上下文 `vif_plug_ovs_privileged`,不配 helper_command 就回退 `sudo zun-rootwrap`,容器里没有,DEL 失败、
capsule 删除卡住——部署侧配 helper_command。**测试床验证的是代码,不是镜像与 chart**。

### 4.11 API 1.53:docker 的一批创建选项(2026-09-17)

DaaS 网关按名拒绝了一串 docker 选项,理由都是"zun 没有字段"。这一版一次补上,全部是创建时字段,
都可为空(空 = 运行时默认,与之前一样)。迁移 `e1f2a3b4c5d6`;对象 Container 1.52、三个 capsule 类 1.10。

| 字段 | 形状 | DockerDriver | CriDriver |
|---|---|---|---|
| `extra_hosts` | `["name:addr", ...]`,≤64,地址可以是 IPv6 | `extra_hosts` | 拒绝(CRI 没有 hosts 条目) |
| `dns_options` | `["ndots:2", "edns0"]`,≤16 | 有自定义 resolv.conf 时写进文件最后一行(覆盖我们的 `ndots:1`),否则 `dns_opt` | 沙箱 `dns_config.options` |
| `ulimits` | `[{"name","soft","hard"}]`,名字限 15 种,-1 = 不限 | `docker.types.Ulimit` | 拒绝 |
| `shm_size` | 整数 **MiB**(与 `memory` 同单位),1..65536 | `shm_size` 字节 | 拒绝 |
| `read_only` | 布尔,**根文件系统**(挂载的只读在 1.52 的 `mounts[].read_only`) | `read_only` | `readonly_rootfs` |
| `init` | 布尔 | `init`(false 也显式传) | true 拒绝,false 放行 |
| `group_add` | `["audio", "1001"]`,≤32 | `group_add`,排在安全上下文加的组之后 | 只收数字 → `supplemental_groups`;名字拒绝(同 `user` 的组名) |
| `oom_score_adj` | -1000..1000 | `oom_score_adj` | `resources.oom_score_adj` |
| `tmpfs` | `{"/path": "rw,size=64m"}`,≤16,路径须以 `/` 开头 | `tmpfs` | 拒绝 |
| `healthcheck.start_period` | 秒 | 纳秒传给 docker | 不适用(CriDriver 不执行命令式健康检查) |
| `healthcheck.disable` | 布尔,不能与 `cmd` 同给 | `Test: ["NONE"]` | 天然成立(同上) |

- **kata 下各自落在哪**:`extra_hosts`/`init`/`group_add`/`ulimits`/`read_only`/`tmpfs` 由 guest 里的
  agent 照做,容器看到的就是它要的;`shm_size` 是 guest 里 `/dev/shm` 的大小,吃的是 VM 的内存;
  `oom_score_adj` 写给 guest 里的进程,宿主看到的是 shim,宿主 OOM 杀谁仍由 VM 的内存上限决定。
- CriDriver 的拒绝发生在建沙箱**之前**(kata 下建了沙箱就是一台 VM)。
- 两个驱动都按**类型**判断字段是否被要求:不带这个字段的对象(测试桩、老的 capsule 成员)什么都不要。
- 顺带修了 `healthcheck` 的 schema:原先成员写在 `items` 下,而 `items` 只对数组生效,对象上什么都没校验。
  现在在 `properties` 下;其他键仍放行(capsule 路径把探针与安全上下文存在同一列)。
- 同 1.49 以来的惯例,新字段不按请求版本门控;1.53 用来让调用方判断服务端有没有这批字段。

### 4.12 API 1.54:动作上的 docker 选项与内容卷属性(2026-09-17)

| 接口 | 新参数 | DockerDriver | CriDriver |
|---|---|---|---|
| create | `environment` 的值可为 `null`(docker 的 `-e NAME`:去掉镜像里的这个变量) | docker-py 写成不带 `=` 的 `NAME` | 拒绝(CRI 只能设变量不能删) |
| create `mounts[]`(仅 `type: bind` 的内容卷) | `mode`(0..0o7777)、`uid`、`gid` | 节点上写文件后 chmod/chown(`Local.attach`,两驱动共用) | 同左 |
| create | `[volume] max_contents_size`(默认 1 MiB,按解码后字节) | 超限 400 | 同左 |
| stop | `signal` | Engine API `POST /containers/{id}/stop?signal=&t=`(docker-py 不支持,直接发) | 经 containerd 任务服务发信号,等 timeout,退了就 `StopContainer(0)`,没退再按 timeout 停 |
| execute | `detach`(须 `run=true` 且非交互) | `exec_start(detach=True)`,立即返回 exec_id,无输出与退出码 | 拒绝(exec 在一次调用里跑完) |
| put_archive | `copy_uidgid`、`no_overwrite_dir_non_dir` | Engine API 的 `copyUIDGID`/`noOverwriteDirNonDir`(直接发) | 拒绝(容器内 tar 做不到) |
| commit(仅推到仓库的路径) | `message`、`author`、`changes`(换行分隔的 CMD/ENTRYPOINT/ENV/EXPOSE/LABEL/STOPSIGNAL/USER/VOLUME/WORKDIR)、`pause` | docker-py 的同名参数;暂停由 manager 做,驱动总传 `pause=False` | 写进镜像 config 与 history(`commit.apply_changes`),非法指令在驱动里先拒 |

- **RPC 兼容**:新参数只在用到时才放进 RPC 消息,老 compute 节点照常接受旧形状的调用(`rpcapi` 里 `extra=...`)。
- 走 Glance 的 commit 路径带任何选项都拒绝(那条路只上传快照)。
- `pause=false` 时 manager 不暂停,并显式告诉驱动,否则 docker 自己的默认会再暂停一次。
- `exec -i`(有标准输入无终端)不在这一版;**API 1.59 起能做了**(流式 exec,§4.20)。
- 迁移 `f2a3b4c5d6e7`(volume_mapping 三列);VolumeMapping 对象 1.8。`environment` 改 `DictOfNullableStringsField` 不改指纹,容器对象版本不变。
- ⚠️ **上线要滚四个组件**:db-sync 之后 `zun-api`、`zun-compute`、**`zun-wsproxy`、`zun-cni-daemon`**——后两个也加载 Container 对象,
  旧代码读到值为 null 的环境变量就抛 `Field 'environment[X]' cannot be None`。2026-09-17 生产只滚了前两个:
  `docker run -e NAME` 退出 0 但 attach 输出全丢(wsproxy 加载失败),一台节点的 cni-daemon 列容器也报了 6 次。
- **生产验证(DaaS 第 26 轮)**:`-e NAME`/`--unsetenv`/`--unsetenv-all` 容器里变量确实不在;`--stop-signal`、`stop/restart --signal`
  由容器里的 trap 收到(USR1/INT/USR2/TERM);`exec -d` 3 秒返回、命令 6 秒后落盘;`cp -a` 属主 1000:1000、不带 -a 是 0:0,
  podman 默认 1000、`-a=false` 0;commit 的 CMD/ENV/USER/LABEL/author 进了 Harbor 记录的 config,message 进了 history,
  跑出来的镜像输出改过的 CMD;`--change RUN` 被拒;secret `uid=1000,gid=1000,mode=0400` 容器里是 `400 1000:1000`,
  默认 `444 0:0`;kube `defaultMode: 0400`/items `mode: 0444`/无 mode 分别是 400/444/644。

### 4.13 只给 entrypoint 时不再补镜像的 CMD(2026-09-18)

DockerDriver 建容器前,只要 entrypoint 或 command 有一个没给,就把两个都从镜像补上。docker 自己的规则
(moby `daemon/commit.go` 的 `merge()`)是:**请求给了 entrypoint,就不用镜像的 CMD**。于是只给 entrypoint
的容器被塞了镜像 CMD 当参数——生产实测 `docker run --entrypoint echo nginx:alpine` 打印
`nginx -g daemon off;`,真 docker 打印空行;k8s 的 `command:` 不带 `args:`(经 DaaS `kube play`)同样中招,
而 k8s 的语义与 docker 此处一致(给了 command 就忽略镜像 CMD)。

改为 `_merge_image_command()`:没给 entrypoint 才读镜像,补 entrypoint,并在没给 command 时补 CMD;
给了 entrypoint 就原样下发,不读镜像。不改 API、不改对象、不用迁移,只需重建 zun-compute。
测试 `zun/tests/unit/container/docker/test_image_command.py`(四种组合+镜像两者皆无)。
走 Glance 的建容器路径本来就不补,不受影响。

### 4.14 带 `%` 的错误信息不再变成 500(2026-09-18)

`ZunException` 总是拿消息做 `message % kwargs`(kwargs 至少有 `code`),且只兜 `KeyError`。调用方传进来的
现成消息一旦含字面 `%`——docker 错误里 URL 编码的路径 `%2Fno%2Fsuch` 就是——格式化抛 `TypeError`,外层
`translate_exception` 再包成 500 "Unexpected error: must be real number, not dict"。生产表现:`docker cp`
从容器里不存在的路径往外拷,驱动已把 docker 404 转成 `Invalid`(400),租户却看到 Internal Server Error。
改为:只有带了 `code` 以外的格式化参数才格式化(类模板照旧),兜底加 `TypeError`/`ValueError`。
经 RPC 反序列化(oslo.messaging 用原文+kwargs 重建)同样保持原文。测试
`zun/tests/unit/common/test_exception.py::TestMessagesWithPercentSigns`,旧代码上 4 条失败、报的正是生产那句。

### 4.15 API 1.57:exec 按请求给超时(2026-10-25)

`execute?run=true` 原来只能等 `[docker] execute_timeout`(生产 30 s)或 `[container_driver] cri_exec_timeout`
(默认 30 s),而且这个值必须小于全局 `rpc_response_timeout`(默认 60 s):命令比 RPC 活得久,调用方拿到的是
"节点不应答"而不是超时本身。跑几分钟的命令(qinling 的 Zun 编排后端按函数超时同步调用)只能放弃同步、改轮询。

- 新参数 `timeout`(秒),1.57 起;只对"运行并等待"的命令有效,和 `detach`、`interactive`、`run=false` 同用都是 400。
- 上限 `[api] max_execute_timeout`(默认 300,运维可调);超出 400 并说出上限。请求在命令跑完前一直占着一个
  zun-api 工作线程,这个上限就是"一个调用方最多能占一个线程多久"。
- 带了 `timeout` 时 RPC 走 `_call_bounded`,截止 = `timeout` + `rpcapi.EXEC_REPLY_MARGIN`(30 s)。余量必须大于
  CRI 驱动自己在命令超时后的等待(`cri/driver.py` 的 `EXEC_REPLY_MARGIN`,15 s,运行时杀命令再排空输出),
  否则两边同时到点,调用方听到的是节点不应答;测试 `test_the_margin_outlasts_the_node_s_own` 钉住这个关系。
- 不带 `timeout` 时一切照旧:RPC 消息里不放这个参数,manager 也不往驱动传,老 compute 节点和老驱动照常接受。
  ⚠️ 反过来,带 `timeout` 的请求发到还没升级的 compute 会失败,所以**先升 compute 再升 API**(或一起升)。
- docker 驱动的超时信息现在说出等了多少秒(仍是 409 Conflict);CRI 驱动仍是 400(`Command did not finish
  within N seconds`)。两种状态码不一致是原有行为,这一版没动。
- 测试 `zun/tests/unit/api/controllers/v1/test_exec_timeout.py`、`zun/tests/unit/compute/test_exec_timeout.py`,
  旧代码上 17 条里 13 条失败(通过的 4 条正是"不带时和以前一样")。
- ⚠️ 849daed6 上线(rev 59)后实测:带 `timeout` 的请求全部 500(`_call_bounded() got multiple values for argument
  'timeout'`)。`_call_bounded` 自己的截止参数也叫 `timeout`,和 RPC 参数撞名;单测把 `_call_bounded` 整个 mock 掉,
  没测出来。改名 `rpc_timeout`,补 `test_through_the_real_bounded_call`(走真实 `_call_bounded`,只 mock RPC client;
  旧代码上复现同一个 TypeError)。

### 4.16 按 digest 引用的镜像按 digest 拉取和运行(2026-10-26)

`image` 写成 `repo@sha256:…` 时,`parse_image_name` 只取 name 和 tag,digest 被丢掉、tag 补成 `latest`:docker 路径
拉的是 `repo:latest`。仓库里没有 `latest` 时报 404 `manifest unknown`(qinling 按 digest 钉运行时,生产实测撞上);
有 `latest` 时更糟,跑的是另一个镜像。胶囊走 CRI 驱动,直接用原始引用,不受影响。

- `parse_image_name` 有 digest 时把它放在 tag 的位置返回(同时给了 tag 也以 digest 为准)。docker 的
  `/images/create` 接受 `tag=sha256:…`。
- 新增 `utils.image_reference(repo, tag)`:tag 里有 `:` 就是 digest,用 `@` 拼回去,否则用 `:`。docker 镜像驱动的本地查找、
  docker 驱动建容器(含胶囊里的容器)、CRI 驱动的 `pull_image`、`image_pull` 的 inspect,原来各自用 `:` 拼,都换成它。
- `image_pull`(images API)按 digest 拉到的镜像没有 `RepoTags`,原来取 `RepoTags[0]` 会 IndexError;现在没有就保留请求时的 repo/tag。
- 拉取策略:digest 不是 `latest`,默认 `ifnotpresent`,和固定 tag 一样;digest 不可变,本地有就是同一个镜像。
- 测试 `zun/tests/unit/image/docker/test_image_digest.py` 从引用字符串经 `parse_image_name` 一直走到 docker 客户端
  (只 mock 客户端),旧代码上 6 条里 5 条失败(通过的那条是"tag 和以前一样")。

### 4.17 API 1.58:同步 exec 的输出有上限、stdout/stderr 分开、截断看得见(2026-10-27)

`execute?run=true`(以及胶囊的 `execute`)把命令的全部输出读进内存,经 RPC 原样带回 API。没有任何上限:
一条 `cat` 大文件就能把 compute 节点和 API worker 撑大到文件那么大。另外输出不是 UTF-8 时(二进制、图片),
compute 回 RPC 前做 JSON 序列化直接 `UnicodeDecodeError`,调用方只拿到 500。

- 新选项 `[compute] exec_output_limit`(默认 65536 字节,最小 1024,最大 2 MiB):stdout、stderr 各保留这么多。命令照常跑完、
  退出码是真的,超出的部分边读边丢。docker 驱动的 `read_exec_output` 改成边收边拆帧(以前是全部收齐再拆),
  任何时刻只持有已保留的部分加不到一个帧头。
- CRI 驱动:containerd 的 `ExecSync` 自己攒满整段输出再一次性返回(每路最多 16 MiB,超出静默截断,
  `maxStreamSize`),所以只能在收到后截;某一路恰好 16 MiB 也按"已截断"标记。gRPC 通道的
  `max_receive_message_length` 从默认 4 MiB 调到 33 MiB:以前两路合计超过 4 MiB 时 `ExecSync` 直接
  `RESOURCE_EXHAUSTED`,走不到任何截断逻辑(kubezun 会话指出)。这个通道探针也在用,只调大接收上限,探针行为不变;
  截断只加在 `execute_run`(API 发起的同步执行)上,探针走的 `_exec_in_container` 没动。
- ⚠ **RPC 上传的一律是 base64**(`ExecOutput.as_wire`:`stdout_b64`、`stderr_b64`、`output_b64`、`output_truncated`),
  调用方看到的字段由 API 侧的 `exec_output.client_fields` 生成(`compute/api.py` 的 `container_exec`)。第一版在 compute
  就把输出转成文本放进回复,kubezun 会话核对时实测指出:RPC 载荷是 `ensure_ascii` 的 JSON,oslo.messaging 还要再包一层 JSON,
  NUL 或中文一个字节在消息里要 7 个字节,回复里同一份内容又出现两次(各流 + 合并),上限 L 时最坏约 28L,
  1 MiB 就是 28 MiB,超过 RabbitMQ 16 MiB 的单条上限:不是截断,而是 compute 发不出回复、API 等到超时报 500。
  base64 不管内容是什么都是 4/3,最坏约 5.33L:1 MiB → 5.33 MiB、2 MiB(选项上限)→ 10.67 MiB。测试
  `test_the_largest_reply_fits_the_broker_s_message` 用真实的序列化器和 `serialize_msg` 包装钉住这一点。
  ⚠ 滚动升级时:新 compute 配旧 API,旧 API 会把 `*_b64` 原样转给调用方、没有 `output`。**先升 API 或一起升**。
- CRI 驱动收到 `RESOURCE_EXHAUSTED`(containerd 自己的 `max_send_message_size` 默认也是 16 MiB,超过就拒发)时
  给一句清楚的 400,不再是 500。"≥ 16 MiB 标记截断"只有节点放大了这个发送上限才会走到。
- 新模块 `zun/container/exec_output.py` 的 `ExecOutput`:两路分别保留,记住写入顺序,`combined` 按原顺序交错
  (老字段 `output` 和以前一样;CRI 仍是 stdout 在前、stderr 在后)。
- 回复新增字段(按本 fork 惯例对所有版本都返回,1.58 只记录出现的版本):`stdout`、`stderr`、
  `stdout_encoding`/`stderr_encoding`(`utf-8`,或不是 UTF-8 时 `base64`,原样保真)、`output_truncated`
  (被截断的流)、`output_replaced`(不是 UTF-8 的流)。截断切在多字节字符中间时丢掉那半个字符,仍按文本给。
  `output` 必须是字符串,里面的非 UTF-8 字节换成替换字符;被截断的流在合并输出里同样丢掉末尾半个字符,`output` 和该流字段一致。
- 响应头 `X-Zun-Output-Truncated`、`X-Zun-Output-Replaced`(值为流名,逗号分隔)对任何版本都给:固定在老版本、
  只读 `output` 的调用方(kubezun 固定 1.40)也能知道输出被截断或改过。交互式 exec(`run=false&interactive=true`)
  回复和以前完全一样,不带这两个头。
- 驱动仍可只返回一整块输出(老接口),manager 用 `ExecOutput.from_combined` 包一下。
- **不做的**:不存任何执行结果(用户定:存储的代价不可评估,恶意调用能打爆存储)。不一直占着 API 的做法是
  流式执行(非终端 exec 也走 wsproxy 多通道),另做。
- 测试 `zun/tests/unit/compute/test_exec_output.py`、`zun/tests/unit/api/controllers/v1/test_exec_output.py`、
  `zun/tests/unit/container/docker/test_utils.py`(`TestReadExecOutput`):只把新模块放进旧代码(69a42c84)时,32 条里 18 条失败
  (通过的是新模块自身、交互式不变、旧 compute 回复照传这类);在第一版 0780a601 上 4 条失败(最坏回复超 16 MiB、
  经真实序列化后二进制和整块输出、CRI 拒发)。compute 那组走真实的 RPC 序列化器:旧代码上二进制输出在这里抛
  `UnicodeDecodeError`。读取测试的写入端加了超时:读取方提前出错时,写入线程不会卡在满的 socket 上让清理永远等。

### 4.18 docker 路径 exec 超时后真正杀掉命令(2026-10-27)

docker 驱动的同步 exec 超时(`[docker] execute_timeout` 或 1.57 的 `timeout`)只是不再读、回 409,命令在容器里继续跑:
docker 没有停止 exec 的接口。qinling 的 Zun 后端一个容器一次只跑一个执行,超时没杀掉的命令会和下一个执行抢 CPU 和内存。

- `DockerDriver._kill_exec`:超时后 `exec_inspect` 还在跑,就 `ctr --namespace moby tasks kill --exec-id <exec id> -s SIGKILL <容器 id>`。
  docker 把每个 exec 作为容器 task 的一个进程、以 exec 自己的 id 交给 containerd(moby 命名空间),kill 走 shim,kata 虚机里的进程也能杀到。
  生产实测(zun-worker1,kata-qemu):`detach` 起的 `sleep 300` 被杀,exec 退出码 137,容器主进程不受影响。
- 尽力而为:杀不掉只记 WARNING,调用方照样拿到超时。`ctr` 的用法与孤儿清扫相同(`run_as_root`)。
- CRI 驱动不受影响:`ExecSync` 的超时由运行时自己杀命令。
- 测试 `zun/tests/unit/compute/test_exec_timeout.py`(3 条,mock 的是 `utils.execute` 和 docker 客户端这两个边界),旧代码上
  "超时后会杀"失败;`test_docker_driver.test_execute_run_timeout` 原断言"超时后不 inspect",改为只 inspect 一次。

### 4.19 节点上的错误不再把 traceback 返回给调用方(2026-10-27)

compute 节点上抛出的异常经 oslo.messaging 回到 API 时,`deserialize_remote_exception` 把节点的 traceback 拼进了异常消息。
`NoExceptionTracebackHook` 本来就是为了切掉它(注释写明是安全问题),但只切 `title`;错误中间件(`parsable_error`)把
`description` 原样作为 `detail` 返回,于是每个来自节点的错误(exec 超时 409、运行时拒发 400 等)都把节点的文件路径和源码行
带给了租户。生产实测(rev 64,`timeout=2` 的 `sleep 30`):`detail` 1927 字节,大部分是 traceback。kubezun 会话在测试床发现。

- hook 对 `title` 和 `description` 都切。`CONF.debug` 时保留的规则不变。
- 测试 `zun/tests/unit/api/controllers/v1/test_remote_traceback.py`:用 oslo.messaging 真实的 `serialize_remote_exception` /
  `deserialize_remote_exception` 造出节点回来的异常,只 mock RPC 这一层,走完整 API 栈;旧 hook 上失败(detail 带 traceback)。

### 4.20 API 1.59:流式 exec——API 立即返回,命令输出经 wsproxy 边产生边转发(2026-10-27)

同步 exec(1.57/1.58)让 API 线程一直等到命令结束,qinling 的函数执行和 kubezun 的 `kubectl exec -i`/`kubectl cp` 都被它
卡住;而把结果存进数据库或缓存再让客户端来取,用户否决了(输出可能是任意二进制,体积不可控,"代价不可评估")。所以改成:
**Zun 不存任何东西,输出边产生边转发,有背压**。

- **发起**:`execute?run=true&stream=true[&stdin=true][&timeout=N]`(容器与胶囊都有;胶囊的 timeout 只随 stream 提供)。
  compute 只**建**不**启动**命令(docker `exec_create`,CRI `Exec` 拿流 URL,都不带 tty,stdout/stderr 分开),API 立即回
  `{exec_id, proxy_url, protocol: v5.channel.k8s.io, output: null, exit_code: null}`。`stream` 不能与 interactive/detach/run=false
  同用,`stdin` 必须随 `stream`。
- **令牌**(`zun/websocket/exec_token.py`):Fernet 加密 + 签名,`[websocket_proxy] exec_token_key`(API 与 wsproxy 共用,未设
  则流式被拒 409)、`exec_token_ttl`(默认 30 s)。里面是容器 uuid、节点、运行时目标(CRI 的 loopback URL / dockerd 地址与 exec id)、
  stdin、timeout。**不写数据库**;只能用一次靠运行时(docker exec 只能 start 一次,CRI 流 URL 一次性)。加密而不只是签名:
  运行时的内部地址不给调用方看。
- **协议**(`zun/websocket/channel.py`):Kubernetes 通道协议,每条 websocket 消息 = 1 字节通道号 + 数据;0 stdin、1 stdout、
  2 stderr、3 结束状态、255 关闭(`[255,0]` = stdin EOF,v5 才有)。结束时通道 3 发 `metav1.Status`:Success /
  NonZeroExitCode + ExitCode cause(同 kubelet)/ **Timeout(本 API 自定义)**。
- **握手**(`websocketproxy.validate_connection`):wsproxy **先拨通运行时再回 101**,所以 101 里的 `X-Zun-Exec-Protocol`
  是实际协商结果(v5 = 能关 stdin);客户端按名字要 v5/v4.channel.k8s.io 子协议时也按实际结果选,否则仍是 websockify 的
  `binary`。令牌无效/过期/别的容器的 → 403,运行时拒绝/拨不通 → 502,body 一句原因,不含地址,不在日志里打 traceback。
- **CRI(胶囊)**:原样转发运行时的帧,向运行时先提 v5、只给 v4 时退回 v4;v4 下客户端发 `[255,…]` 立即回 BadRequest 并结束
  (转过去会被忽略,命令永远等不到 EOF)。stdin 由单独线程写,命令不读 stdin 也不会堵住输出。客户端断开或超时 → 硬断后端连接,
  运行时随之结束命令(fork containerd main.20261027 保证;实测上游 2.2.2 对硬断也会结束)。
- **docker**:wsproxy 用节点 dockerd 的远程地址(生产即 mTLS 2376)`exec_start` 劫持连接,把 8 字节头的复用流翻译成通道帧,
  stdin 原样写入,`[255,0]` → 半关闭写方向(经 dup 的 fd,TLS 状态不丢;dockerd 对 exec 设了 CloseStdin);结束后
  `exec_inspect` 取退出码。dockerd 不会因连接断开而结束 exec,所以**超时或客户端断开时 wsproxy cast `container_exec_kill`**
  给节点,节点用 4.18 的 `ctr tasks kill --exec-id` 杀掉(kata 下也有效)。杀了还不结束的,10 s 后照样回 Timeout 给客户端。
- **背压**:发给客户端未取走的超过 `[websocket_proxy] stream_buffer_limit`(默认 1 MiB)就停读运行时。超时由独立定时线程执行
  (主循环可能卡在向不读的客户端发送),它只负责结束命令,结束状态由主循环发出。
- **不变**:同步 exec、交互式(tty)exec、1.58 的字段;不带 stream 的请求与以前完全一样。RPC 新增 `container_exec_stream`
  (call,短)与 `container_exec_kill`(cast,来自 wsproxy)。
- **部署**:`exec_token_key` 进 zun-values-secret;生产 wsproxy 在控制节点,能拨各节点 dockerd(mTLS),但**拨不到 containerd
  只听 loopback 的流服务器**——生产上胶囊的流式(以及现有交互式)exec 要等 wsproxy 上计算节点(DaemonSet,kubezun 会话跟进)。
- **验证**:单测 `zun/tests/unit/{api/controllers/v1,compute,websocket}/test_exec_stream.py`。端到端用真 wsproxy:本机 dockerd
  (stdout/stderr、退出码、stdin 关闭、二进制、32 MiB 慢读者下处理进程内存不涨、超时 3.1 s 杀掉、断开即杀、令牌拒绝/复用/过期、
  32 并发 sleep 2 共 2.7 s)、本机上游 containerd 2.2.2(v4)与 fork main.20261027(v5:`wc -c` 收到 `[255,0]` 后输出 70000)。

**2026-10-27 补修(同一批上线)**:
- **v4 客户端握手 400**:只报 `v4.channel.k8s.io` 的客户端(qinling)被 websockify 回 "Invalid protocol selected"。现在从客户端
  报的子协议里选**双方都会的最新版**(v5 运行时也能服务 v4 客户端,v4 下关 stdin 照旧回 BadRequest)。
- **结束时没有 close 帧、排队帧可能丢**:结束前先把 websockify 队列里的帧发完(`_drain`,最多 30 s),再发 `CClose(1000)`。
- **docker-py 吞掉随 101 一起到达的输出**:`exec_start(socket=True)` 把和响应头同一批读进 HTTP 缓冲的字节丢了(假服务器实测
  5008 字节一个不剩)。新 `docker_utils.start_exec()` 把缓冲里已读到的字节取出来先处理;**同步 exec 也受益**(生产现有问题:
  输出偶发缺开头)。
- **CRI 客户端断开时改硬断**:上游 containerd 对优雅关闭不杀命令,只有硬断才杀。
- **docker 连接读失败不再当成 EOF**:回 Failure "the output is incomplete",并让节点杀命令。
- **⚠ 已知未结论:docker 路径偶发丢尾**。10-27 上午 32 MiB 输出约 50 轮里 7–8 次少最后 128/160 KiB(32 KiB 整数倍),状态仍是
  Success;wsproxy 计数显示是 dockerd 给的就少(读到多少转多少、无读错误)。可疑点 moby `daemon/monitor.go:226` exec 退出后只等
  2 s 就关流,但四种复现手段都没复现,之后 110 多轮(含直读 dockerd 对照 30 轮)全完整。现在每次 docker 流结束都在 INFO 记
  "N bytes from the docker daemon",再出现时与命令实际输出量对比即可定位。CRI 路径无此现象。

### 4.21 会话令牌签名、短时、一次性;wsproxy 前置 Envoy(2026-10-27)

生产 wsproxy 改 DaemonSet(hostNetwork,每节点一份,胶囊路径才连得到 loopback 上的 containerd 流服务器)后,节点 IP 上的端口
**租户网络可直达**(10-27 实测 daas-test 租户网络能连所有基础设施网段)。原来的问题:websockify **每个连接先 fork 再验令牌**;
attach / 交互式 exec / logs 的令牌是库里的 UUID,**永不过期、可反复用**。用户定的原则:gateway 仍是默认入口,但 **wsproxy 自身
必须安全,不能只靠防火墙**。做法(用户批准 Envoy 边车方案,不自己重写服务端模型):

- **令牌改 JWT**(`zun/websocket/console_token.py`,ES256):zun-api 用 `[websocket_proxy] token_signing_key`(EC P-256 私钥 PEM)
  签,声明 `iss=zun`、`aud=zun-wsproxy`、`sub`=容器 uuid、`knd`=attach/exec/logs/stream、`eid`=exec id、`tok`=原来的令牌、`exp`。
  有效期:attach/exec/logs `console_token_ttl`(默认 60 s,只管"多久内必须连上",连上后跟会话走),流式 `exec_token_ttl`(30 s,
  里面的 `tok` 仍是 Fernet 加密的运行时地址,不给调用方看)。公钥在谁手里谁就能验:Envoy、wsproxy。
- **wsproxy**(`token_verify_key` 公钥 PEM):**所有会话都在 101 之前验**——签名、过期、`sub`/`knd`/`eid` 对得上;库里的会话
  再比 `tok` 与行里的令牌,**原子清掉**(`db.api.consume_console_token`,`UPDATE … WHERE token=?`,并发两个连接只有一个成功)。
  坏的、过期的、用过的、别的会话的 → **403 + 一句原因**,没有 101。没配公钥 = 老行为(裸 UUID、不过期),上游/devstack 不受影响。
  ⚠ 没有 Envoy 时 fork-先于-验证 仍在:**暴露给不可信网络必须前置反向代理**。
- **重连**:令牌一次性 → 重连要重新调 API(attach / execute interactive / logs)拿新地址。Horizon 刷新页面本来就重新 attach。
  响应格式不变(令牌对客户端是不透明字符串),不加 microversion。
- **Envoy 边车**(`tools/wsproxy-edge/envoy_config.py` 生成;JWKS 由 `python -m zun.websocket.console_token verify.pub` 导出):
  TLS 终结(握手超时)、`jwt_authn`(从 `token` 参数取,验签名+exp,失败 401,**wsproxy 根本看不到**)、只放 websocket upgrade
  (其余 404)、`request_headers_timeout`、按客户端地址限速(local_ratelimit 动态描述符)、全局连接上限(overload manager)、
  到 wsproxy 的会话数上限(circuit breaker)、`stream_idle_timeout`/路由超时 0(不说话的命令不是空闲)。**两个连接池**:来源在
  `TRUSTED`(gateway/节点地址)的走大池,其它来源(直连的租户)共用小池且头部超时更短——**直连洪水只能耗尽小池,碰不到 gateway
  那条路**。Envoy **不能按单个来源限并发**,这一层留给主机防火墙(nftables `ct count`)。
- **验证**(10-27,本机实验:Envoy 1.37.11 宿主网络 + 真 forking wsproxy + sqlite + 本机 dockerd/fork containerd):
  端到端 16 项全过——docker/CRI 流式经 Envoy(wss)、attach/logs、同一 URL 第二次 403、过期/伪造/无令牌/裸 UUID 在 Envoy 401 且
  wsproxy 日志 0 行、绕过 Envoy 直连 wsproxy:好令牌 101/复用 403/裸 UUID 403/流式令牌冒充 attach 403、浏览器 Origin 经 wss、
  不说话的命令(20 s 与 400 s)最后照样拿到输出和 Success。洪水:127.0.0.2 同时 1500 慢速连接 + 200 路无令牌请求 + 500 半截 TLS
  60 s,127.0.0.1 照常跑流式 exec——单池配置下 17 次失败 7 次(全局上限被占满),**分池后 16/16 成功、p50 0.159 s(无洪水 0.161 s)**,
  wsproxy 子进程峰值 1(洪水一个都没 fork 出来)。
- **心跳保活(10-27 晚补)**:生产 gateway(Cilium operator 的 `proxy-stream-idle-timeout-seconds`,默认 300,写进所有监听器的
  HCM,不能按路由覆盖;设 0 也回落到 Envoy 自己的 300)会切断 300 s 没有帧的流——`sleep 400` 的会话在 301 s 被断(OpenStack-2026.2-Upgrade
  实测)。用户不放宽全集群。新增 `[websocket_proxy] heartbeat`(秒,默认 0 不发,上游行为不变;生产设 60):attach/logs/交互式 exec
  经 websockify 自带的 heartbeat(`zun-wsproxy` 现在把它传进去),流式 exec 的两个 relay 循环在 heartbeat 秒内没给客户端发过任何帧、
  且发送队列为空、socket 可写时发 ping。本机复现:Envoy 去掉路由级 `idle_timeout`、`stream_idle_timeout: 30s` 模拟 gateway,命令沉默
  45–90 s——heartbeat=0 四种会话(attach、logs、docker 流式、CRI 流式)都在 ~31 s 被断;heartbeat=10 全部收到最后的输出和 Success。
  ⚠ 实验时注意:Envoy 路由级 `idle_timeout` 会覆盖 HCM 的 `stream_idle_timeout`(边车配置里设 0 就是为此),拿它模拟 gateway 要去掉。

### 4.22 systemd cgroup 驱动的节点上 runc capsule 起不来(2026-10-27)

zun-worker 同时是 Kubernetes 节点,containerd 的 runc 为 kubelet 配了 `SystemdCgroup = true`。驱动给沙箱的 cgroup 父路径
一直是 cgroupfs 写法 `/zun.slice/<uuid>`,runc 直接拒绝:`runc create failed: expected cgroupsPath to be of format
"slice:prefix:name"`——**所有 runc capsule 都起不来**(OpenStack-2026.2-Upgrade 会话发现,本机 fork containerd main.20261027 +
SystemdCgroup 复现)。kata capsule 不受影响(kata 的 cgroup 由 shim 管,containerd 配置里没有 SystemdCgroup)。

光改名字不够:**systemd 会把手写进 slice 文件的上限改回 max**——实测预先写好 cpu.max/memory.max,沙箱一起来就变 `max`;
起来后再写,一次 `daemon-reload` 又变回 `max`。只有 slice 自己的属性(`systemctl set-property`)经得住。所以改成和 kubelet 的
systemd 驱动同样的做法:

- **判断**:`[DEFAULT] cri_cgroup_driver`(auto/cgroupfs/systemd,默认 auto)。auto 时按 runtime 读 containerd 配置
  (CRI `Status(verbose)`,和 snapshotter 同一份)里的 `SystemdCgroup`,每个 runtime 只问一次;读不到不记住,下次再问。
- **命名**:systemd 的 runtime 用 `zun-<uuid 的 - 换成 _>.slice`(systemd 把 `-` 当层级,kubelet 对 pod uid 也这么换),
  落在 `zun.slice` 下;containerd 看到 `.slice` 结尾自动用 `slice:cri-containerd:<id>` 格式。cgroupfs 的 runtime 不变。
- **pod 上限**(cri_pod_cgroup_runtimes 里的 runc/runsc):建沙箱**之前** `systemctl set-property --runtime <slice>
  CPUQuota= CPUQuotaPeriodSec= MemoryMax= MemorySwapMax=`(slice 不存在时 systemd 自己建),失败即拒绝(不让租户无限制跑)。
- **块 IO**:`IOWeight=`、`IO{Read,Write}{Bandwidth,IOPS}Max=/dev/block/MAJ:MIN N` 设在 slice 上。
- **删除**:`systemctl stop` + `systemctl revert`(否则 slice 和 /run/systemd/system.control 下的 drop-in 永远留着)。
- zun-compute 是特权容器、hostPID、挂了宿主 `/run`,镜像里有 `systemctl`,经宿主 systemd 的 socket 操作——**但要带
  `SYSTEMD_IGNORE_CHROOT=1`**,见下面的补记。
- **验证**:单测(命名、自动判断与缓存、配置覆盖、上限与 IO 属性、失败即拒、释放);真驱动代码对 SystemdCgroup 的 containerd 实验
  实例走完整流程:slice 名正确、cpu.max `50000 100000`、memory.max 256 MiB、swap 0、io.weight 2930、io.max wbps=10 MiB/s,
  `daemon-reload` 后不变,沙箱 scope 在 slice 下,删除后 slice 与 drop-in 都没了。

**补记(同日,生产验收发现):上面的属性在生产上一个都没设上,而且没报错。**zun-compute 容器和宿主共用 PID 1,但根目录不同,
`systemctl` 据此判定自己在 chroot 里,对 set-property/show/stop/revert 一律打印 `Running in chroot, ignoring command
'set-property'` 然后**退出码 0**。驱动只看退出码,以为设上了,失败即拒从没触发;删除时 stop/revert 同样被忽略,slice 留着
(OpenStack-2026.2-Upgrade 会话在 worker2 上发现:slice 在,CPUQuota/MemoryMax/MemorySwapMax 全是 infinity;各容器自己的
cpu.max/memory.max 由 runc 写在容器 scope 上,仍然生效,缺的是 pod 上限)。上面的实验是在宿主上直接跑驱动代码,不在
chroot 里,所以没暴露。修法:

- 所有 systemctl 调用带 `SYSTEMD_IGNORE_CHROOT=1`:要操作的本来就是宿主 systemd,经共享 `/run` 下它的 socket 连得到。
- **不信退出码,回读**:set-property 之后 `systemctl show` 这些属性;按原名显示的要和设的值逐字相同,改了名显示的
  (CPUQuota→CPUQuotaPerSecUSec,CPUQuotaPeriodSec→CPUQuotaPeriodUSec,单位也变)要求不再是 infinity。不符即拒绝建沙箱,
  报出哪几个属性没设上。
- **验证**:新单测(chroot 被忽略时失败即拒、回读不符时失败即拒;在无修复代码上先看它失败);用生产镜像 05fe9d4e,
  特权 + `--pid=host` + 挂宿主 `/run`(和 zun-compute 相同)跑改后的驱动代码:不带变量时复现 `Running in chroot` + rc 0,
  带变量后宿主上 MemoryMax 268435456、CPUQuotaPerSecUSec 500ms、IOWeight 100,一个 systemd 不接受的值被拒绝,释放后
  drop-in 清零。

### 4.23 docker 路径杀 exec 时连它起的子进程一起杀(2026-10-28)

qinling 在生产测流式 exec 发现:`sh -c 'echo started; sleep 125'`,客户端断开后 `sleep` 还在跑,`timeout=60` 也没杀掉它。
原因不在 wsproxy:断开它看到了,也让节点杀了(本机复现,日志有 "Client left" 和 kill)。是 §4.18 的 `ctr tasks kill --exec-id`
**只杀 exec 自己那个进程**——`sh` 死了,`sleep` 被过继给容器的 init,一直跑到自己结束。超时那条路一样(会话结束时看门狗
随之取消是对的:命令已经让杀过了)。

- docker exec(非 tty)起的进程自成一个进程组(pgid = 它自己的 pid),它起的子进程都在组里(本机实测)。
  `DockerDriver._kill_exec` 改成:exec 的 pid 是这个节点能直接看到的(和容器 init 同一个 pid 命名空间,且不是节点自己的
  命名空间——即 runc),并且它是组长,就 `kill -s KILL -- -<pgid>` 杀整组;否则照旧 `ctr tasks kill`。
- kata 下 docker 报的 pid 是虚机里的,不能拿来在宿主上发信号(同号的宿主进程是别的东西),所以不碰,照旧 `ctr`。
  ⚠ **kata 下仍然只杀顶层进程**:kata agent 的 `do_signal_process` 对 exec 只 `kill(pid)`。要修得改 agent(对 exec 的
  SIGKILL 杀进程组),不在 zun。
- 自己 `setsid` 出去的进程(守护进程化)不在组里,杀不到——和 `kubectl exec` 断开的行为一样。
- CRI 路径(fork containerd + runc)本机实测断开和超时都已连子进程一起杀,不用改。
- 同步 exec(1.57 超时)和流式 exec(断开、超时)都走 `_kill_exec`,一起修好。
- 测试 `test_exec_timeout.TestTheWholeCommandIsKilled`(5 条:runc 杀组、kata 不碰、别的命名空间不碰、不是组长单杀、pid 已没了
  照旧),旧代码上"杀组"那条失败;本机经 Envoy 端到端:断开后 3 s 子进程没了,`timeout=5` 5.2 s 回 Timeout、子进程没了。

### 4.24 docker 路径 VM/gVisor 运行时的容器默认解析不了 DNS(2026-10-29)

zun-worker4 接入时端到端测出来,zun-worker1 上一样:没带 `--dns` 的容器,runc 下解析正常,kata-qemu 和 runsc 下
`nslookup` 一律失败,网络本身是通的(能 ping 网关,capsule 同网络 DNS 正常)。默认运行时就是 kata-qemu,所以**没带
`--dns` 的容器基本都解析不了**。

- 原因:用户自定义网络(kuryr)上 docker 把 resolv.conf 写成 `nameserver 127.0.0.11`,内置解析器在容器的网络命名空间里
  监听。runc 的进程就在那个命名空间里;kata 的进程在虚机里,runsc 的进程在 gVisor 自己的网络栈后面,它们的 127.0.0.11
  后面什么都没有。提交 e8545239 早就为这种情况绑挂了自己的 resolv.conf,但**只在容器自己要了解析器时**才写。
- 修法:新选项 `docker_resolver_runtimes`(默认 `runc, crun, io.containerd.runc.v2`)列出够得着 127.0.0.11 的运行时;
  不在单子上、容器又没要解析器的,`DockerDriver._subnet_resolvers` 取它所在网络各子网的 `dns_nameservers`(去重、按顺序),
  交给 `_write_resolv_conf` 写成绑挂的 resolv.conf——和 CRI 路径给 capsule 沙箱的是同一份。容器自己要的(`--dns`)仍然优先。
- 子网都没写 `dns_nameservers` 时没有可给的,照旧用 docker 的并记 WARNING。
- runc 不变:它够得着内置解析器,同网络容器按名字互相解析靠的就是它,换成子网的会丢掉这个能力。
- 测试 `test_docker_driver.TestSubnetResolvers`(8 条)+ `TestResolvConfForAVmRuntime` 加 2 条。
- 未改:runc 容器的 search 域里混着 dockerd 所在 Pod 的 `kube-infra.svc.cluster.local` 等,是 docker 从 dockerd 自己的
  resolv.conf 继承的,另说。

### 4.25 capsule 的 runtime 按 capsule 驱动的列表调度(API 1.60,2026-10-30)

给 dockerd 加 kata-dragonball 之前,写 `runtime: kata-dragonball` 的 capsule 一律 "There are not enough hosts available",
而 zun-worker4 宿主 containerd 的 CRI 早就有这个 handler。反过来,写 `runsc` 的 capsule 能调度上去,到节点才失败——
gVisor 在 dockerd 叫 `runsc`,在 CRI 叫 `gvisor`;写 `gvisor` 的则从来调度不上去。

- 原因:`RuntimeFilter` 拿 `host_state.runtimes` 判断,而它只来自 container 驱动(`ComputeNodeTracker` 只取
  `container_driver.get_available_resources()`)。container 驱动是 docker 时,capsule 却由 capsule 驱动(CRI,宿主
  containerd)创建,两边的运行时是分开配置的。CRI 驱动其实早会列 handler(`_available_runtimes`),只是没人用它。
- 修法:`CapsuleDriver.capsule_runtimes()`(CRI:Status 里的 handler;docker:dockerd 的运行时;基类 None=说不清);
  tracker 写进 `compute_node.capsule_runtimes`(新列,迁移 `a7c3e9d2b4f1`,对象 ComputeNode 1.15);`RuntimeFilter` 对
  capsule 查这一张。container 照旧查 `runtimes`。
- None 不是空列表:CRI 没应答时 tracker 留着上次的记录,不清空(清空会把所有指定运行时的 capsule 拒在这台之外);
  从来没上报过的节点(升级前的 zun-compute)值为 null,调度按老办法查 `runtimes`,所以先换 API、后换节点不会拒 capsule。
- `host show` 多一个 `capsule_runtimes`(像本分支其它新字段一样不按微版本门控,1.60 只记它出现的时间)。
- 测试 `test_capsule_runtimes`(13 条:过滤器按类型选表、null 回落、空列表拒绝、tracker 记录/保留/出错不影响其余、
  CRI 未应答为 None);MariaDB 上实跑迁移。
- 生产 2026-10-30 rev 83/84:四台 `capsule_runtimes` = crun、gvisor、kata-clh、kata-dragonball、kata-qemu、runc;
  `runsc` 的 capsule 立即 NoValidHost,`gvisor`(内核 4.19.0-gvisor)和 `kata-dragonball`(kata 虚机内核)的跑起来、DNS 通。
- 顺带看到:gVisor capsule 的 shim 在共用的 `/var/log/zun/capsules/` 下建 `gvisor.log`、`gvisor_panic.log`(所有 capsule
  共用一个日志目录),未改。
- 同日后续:gVisor 的 CRI handler 按官方做法改名 `runsc`(gvisor-installer v0.1.2,kata-containers 会话做;RuntimeClass
  仍叫 `gvisor`,`handler: runsc`)。四台 `capsule_runtimes` 现为 crun、kata-clh、kata-dragonball、kata-qemu、runc、runsc,
  容器和 capsule 都写 `runsc`;过渡期两名并存时实测 `runsc` 的 capsule(worker7,CRI handler runsc)和容器(worker5)
  内核 4.19.0-gvisor、DNS 通。上面"写 `runsc` 的 NoValidHost"是改名前的结果。zun 代码未改。

### 4.26 胶囊 init 容器:校验、删除打断等待、失败语义、securityContext.privileged(API 1.61,2026-11-01)

kubezoo-deploy 反馈原生 sidecar 跑不起来且能被滥用,查下来是几个独立缺陷:

- **init 容器不校验**:`capsule_spec` 里没有 `initContainers`,又是 `additionalProperties: True`,字段不经检查直接进
  `CapsuleInitContainer(**dict)`。现在和 `containers` 同一份 schema,多余字段 400。
- **`securityContext.privileged`**:用户定 zun 保持中性,像 kubelet+containerd,允不允许由部署的 oslo.policy 决定。
  新规则 `capsule:create:privileged`,默认只给管理员,拒绝发生在写任何记录之前。存进容器已有的 `privileged` 字段。
  沙箱也要标 privileged(`_has_privileged_member`),否则 containerd 拒绝。胶囊运行时原来不限制(11-01 用户定由上层控制),2026-12-13 起租户写的被忽略,见 §4.26.1。
- **删除被创建堵住**:创建等 init 时持胶囊的锁,删除排队;每个 init 单独算 3600 秒,轮询间隔不封顶翻倍,单个实际约
  68 分钟(推算)。现在 `manager.container_delete` 在 spawn 之前调 `abandon_create`(RPC 线程里,线程池满也不受影响),
  等待循环和每个成员创建前检查,抛 `CapsuleCreateAbandoned`,走已有的 `_undo_create`,再由排队的删除收尾。
  用内存标记而不是读记录,因为创建保存 task_state 可能盖掉 API 写的 DELETING。轮询封顶 5 秒。
- **init 非零退出**:`STOPPED` 一律算结束,后面的容器照常启动。现在失败即创建失败;读不到退出码不算失败。没有按
  restartPolicy 重试,这和 kubelet 不同。
- **用量**:`_update_usage_from_container` 对未跟踪的容器做移除时会当成新容器加一次用量;创建失败的胶囊走删除就会这样。
  现在什么都不做。
- docker 胶囊驱动的等待未改(生产胶囊驱动是 cri)。
- 生产 2026-11-01 rev 85/86(镜像 ef8a8b71):顶层 `privileged` 的 init 400;临时 member 账号 `securityContext.privileged`
  403(`capsule:create:privileged`);管理员 runc 胶囊的特权 init `CapEff=000001ffffffffff`,同胶囊主容器仍是默认权限;
  `exit 3` 的 init:胶囊 Error、host 清空、状态原因 "Init container ... failed with exit:3"(kubezun 按这段文字判断,别改)、
  端口释放;kata-clh 上 `sleep 3000` 的 init 创建 6 分多钟后删除,21 秒删完,节点用量 0、placement 无分配。
  改前实测:init 顶层 `privileged` API 放行,但 containerd 报 "no privileged container allowed in sandbox",没跑起来。
- 已知:失败的 init 成员记录停在 Creating、退出码只在胶囊状态原因里;打断时日志是 ERROR 带栈(预期路径,只是吵)。
- 后续见 §4.27。

#### 4.26.1 胶囊运行时由平台决定(2026-12-13 用户定)

胶囊模板的 `runtime`(dbb9d8be 加的)原来不检查权限,租户写 `runc` 就拿到一个和宿主机共用内核的胶囊;Docker 容器的同名字段
一直有 `container:create:runtime`(默认管理员)。新规则 `capsule:create:runtime`,默认管理员。**没有权限时是忽略,不是 403**:
kubezun 把 Pod 的 `runtimeClassName` 原样带过来,拒绝会让带这个字段的 Pod 建不出来。胶囊照常创建,用节点的
`container_runtime`,返回里的 `runtime` 是实际用的那个。没有新微版本,只改 zun-api,无迁移。

### 4.27 胶囊按 pod 的方式启动:init 退避重试、原生 sidecar、重建不占巡检(API 1.62,2026-11-01)

- **init 失败按 restartPolicy 处理**:`Never` 还是首次失败就 Error(文字不变);`OnFailure`/`Always` 按 kubelet 的
  退避(10 秒起翻倍,封顶 5 分钟)无限重试,胶囊停在 Creating,原因写进状态原因
  ("Init container X failed with exit:N; trying again in M seconds"),成功后清掉。等待可被删除打断。
  取消了单个 init 3600 秒的上限(pod 也没有)。失败的 init 成员记录现在是 Stopped,带退出码。
- **原生 sidecar**:init 容器写 `restartPolicy: Always`。没加字段,存为 `restart_policy.Name = always`:普通 init 的
  `always` 会被 API 转成 `on-failure`,所以 init 上这个值只表示 sidecar。启动:有 startupProbe 等它通过,没有就算启动,
  失败按退避重来(`Never` 也是);之后一直跑。巡检和探针管它,但它不决定胶囊状态;主容器都不会再跑了就逆序停掉;
  删除时先停主容器,再逆序停 sidecar。普通 init 带探针 400,同 k8s。
- **资源**按 k8s 公式:`max(sum(主容器)+sum(sidecar), 每个 init 运行时的峰值(自身+它之前的 sidecar))`。
- **不占操作线程池**:有 init 的胶囊和重建都走 `utils.spawn_worker`,每胶囊一个线程(同 kubelet 的 pod worker),数量受
  placement 约束。否则 64 个线程池能被租户的胶囊占满。
- **重建不占巡检**:`_rebuild_capsule` 原来在巡检线程里跑,要等 init 跑完。现在巡检把胶囊标 Rebuilding(kubezun 映射
  Pending)后交给 worker,巡检跳过 Rebuilding。失败回到 Stopped,下一轮再试。删除可打断。
- **zun-compute 重启**:Creating(task_state 是 creating)和 Rebuilding 的胶囊,原来没人管,一直卡住。现在启动时恢复:
  有沙箱就重建再跑一遍,没有就失败并放回分配。没有 task_state 的是创建请求还在队列里,不碰。为此建好沙箱后立即存记录。
- **巡检交错了驱动**(`2e7fbab1` 之后):容器驱动是 docker、胶囊驱动是 cri 的节点(默认配置,生产就是),`sync_container_state`
  把胶囊交给 docker 驱动,docker 找不到这些 id,什么都不做。所以这种节点上 CRI 巡检从没跑过:退出不记录、重启策略不生效、
  沙箱死了不重建。生产实测 sidecar 被杀后不重启才发现。现在胶囊交给胶囊驱动。
- **运行中的 init 记录是 Running**(kubezun 报的):原来一直 Creating,上层分不清"还在初始化"和"卡住",kubezun 的超时因此误判。
  exec 改为按成员状态判断(胶囊 Creating/Stopped 时),可以进运行中的 init 和 sidecar,同 pod。
- **并发建沙箱时 CNI 报 NetlinkDumpInterrupted**(kubezun 报的,实测 4 个并发 Pod 中 2 个):读宿主 link 表时另一个 veth 正在建,
  内核标 NLM_F_DUMP_INTR,胶囊直接 Error。现在 `base_bridge_connect` 退避重试 6 次(0.1 秒起翻倍),每次先清掉上次留下的。
- **顺手修的**:`_find_container` 把两种列表字段直接相加,带 init 的胶囊按 container 查日志/exec 都 500(kubezun 报的)。
  `always` 胶囊只要有 init,主容器的策略被改成 `on-failure:10`(API 循环里覆盖了共享变量),主容器正常退出
  后不重启。

### 4.28 胶囊容器的日志:随容器删除,运行中轮转(2026-11-02)

**实测**:测试床 node-04/06 的 `cri_log_root` 下共 858 个日志对不上任何现存记录(129 MB),最早 8 月,
单个最大 22.7 MB。没有任何东西删它们或轮转它们:containerd 只写 CRI 告诉它的路径,删容器时只清自己的目录
(`internal/cri/server/container_remove.go`),这两件事在 K8s 节点上归 kubelet,而这里没有 kubelet。
⇒ **租户打印的内容在租户删掉容器后仍永久留在节点上**,这是数据保留问题,不只是磁盘问题。

- **删除**:`delete_capsule` 和 `delete` 在 sandbox 删完后删 `<uuid>.log*`。删不掉只告警,不让删除失败。
  删除失败且未 force 时保留(记录还在,日志还要能读);force 失败时也删,因为记录一走就再没有东西能叫出这些文件。
- **轮转**:周期任务 `rotate_container_logs`。超过 `cri_log_max_size`(默认 10 MiB)就改名、调
  `ReopenContainerLog`;拒绝时改回原名。没在运行的容器也移开,只是不 reopen:崩溃循环的容器写完就退出,
  实测文件跨重启涨到 16.7 MiB 也没被轮转。查不清谁在运行时不移开这些,移走一个其实还在写的文件,之后就再也找不到它了。保留 `cri_log_max_files` 个(默认 2,含正在写的)。
- **读取**:`show_logs` 从旧到新读所有保留的文件,否则刚轮转完 `--tail` 几乎拿不到东西。
  被切断的长行(运行时写成 `P`…`F` 多条记录)拼回一行,此前每条的换行都留着,结果多一行没时间戳的内容(`4432216e` 起就有)。
  ⚠️ 所以 size×files 就是单次 logs 请求的上限,这也是默认只留 2 个、而不是 kubelet 的 5 个的原因。

**没有做到的**:
- 上限不是硬的:两次检查(`cri_log_rotate_interval`,默认 10 秒)之间写多少都写得进去。
- 容器恰好处于启动中(已打开日志,但 CRI 状态还不是 RUNNING)时被移开,它会继续写那个已改名的文件,直到下次重启。窗口是毫秒级,没有做自愈。
- 轮转和删除没有共用锁。删除恰好落在改名和 reopen 之间时,可能留下一个文件。
- 存量和"记录没了但节点上文件还在"的情况不清扫。CNI 的 0 字节锁文件(`lock_path` 下)是另一回事,也没动。

### 4.29 胶囊不再把节点名告诉租户(2026-11-02)

**实测**:capsule 里 `/etc/hostname` 是 `incus-node-04`,`HOSTNAME` 环境变量读码同样如此。sandbox 的 hostname 留空时,
containerd 不是生成一个,而是写节点自己的主机名(`internal/cri/server/podsandbox/sandbox_run_linux.go:268-276`、
`container_create.go:723-730`)。这段的旧注释把它说成"运行时生成一个",是错的。⇒ 租户知道自己在哪台物理机上。

- **兜底**:没要求主机名时用 UUID 前 12 位(Docker 默认的形状)。capsule 和 Container API 都走这里。
- **`spec.hostname`**:capsule 模板新增,按主机名校验(最多 63 字符,字母、数字、`-`、`.`,首尾是字母或数字),不合法 400。
  字段此前被静默忽略(`capsule_spec` 的 `additionalProperties: True`),所以没有加微版本:旧调用方不受影响。

**没有做到的**:已经在跑的 capsule,其 sandbox 的 `/etc/hostname` 不变,要重建才生效。`/etc/hosts` 没有查。

## 五、共享文件系统的信任边界

**2026-08-11 落成控制。**之前这条只写在文档里,而文档不是控制。

> 本章说的是 share **挂在节点上**的路径。2026-12-13 起胶囊可以在自己的 VM 里挂
> (`[volume] guest_volume_runtimes`),信任单元变成项目,2026-12-14 起再按证书身份
> (`storage_tls`),节点不再持有租户的授权,见 §七 两条(⚠️ 未上生产)。

share 挂在节点上,文件服务器按**客户端地址**授权,所以**信任单元是节点**——不是
capsule,也不是租户。只跑 capsule 的节点上,持有节点身份就等于是平台自己;而与
kubelet 或 nova 共存的节点上,它还等于那台机器上任何以 host network 跑着的东西,
**那是别的租户的负载**。

两条控制,都**默认拒绝**:

1. **`[volume] host_dedicated_to_capsules`**(默认 `false`)。节点必须自己声明
   "这里没有别的租户负载",否则**根本不挂 share**。
   ⚠️ **开通/部署流程必须为纯 KNaaS 节点设置它**,否则 RWX 全线不可用。
2. **授权集宽于单机即拒挂**。本驱动发出的每一条授权都是 `/32`、最后一个挂载走了就
   撤销,**那就是宿主挂载 share 的全部隔离**。一条子网规则——手工加的、别的工具加的、
   运维为了解决另一个问题加的——就把它换成了零,而**capsule 看不出任何区别**。
   非 `ip` 类型的规则同样拒绝(那是另一套授权模型,不由我们判定安全)。

**为什么是拒绝不是告警**:被保护的性质(只有平台读得到租户的文件)**从 capsule
内部不可观测**——一个邻居也能读的 share,和一个私有的 share,长得一模一样,直到
它被读走。**拒绝对能修的人可见,暴露对谁都不可见。**

⚠️ **这不能让共节点形态变安全,也不打算。**它让那个形态**不可用**,直到出现
**凭据属于 share 而不是属于节点**的后端(CephFS + cephx,每 share 一把钥匙),
或者**挂载动作进 guest**(客户端身份 = capsule 自己的 OVN port IP,授权单元与租户
边界重合;代价是存储网对租户网可路由的拓扑反转 + guest 内核 NFS client +
Zun→Kata direct-volume 通道,见 DESIGN §8.2 P3)。

## 六、计量与配额

- **配额**:上游现成(`common/quota.py` + `quotas`/`quota_usages` 表 +
  `/v1/quotas`),按 project 记,capsule 与 container 天然同账。
- **计量**(⚠️ 这一条是最初的情况,**已被下面的取代**:现在有生命周期通知和版本化通知,ceilometer 按主机调 `GET /v1/hosts/{host}/stats`):**Zun 不发任何通知**——唯一的 notifier 引用在
  `common/exception.py:56-84`,且无调用点传值,是死代码。但**走 ceilometer 不需要
  补通知**:用 central pollster 路径(参照 `ceilometer/load_balancer/octavia.py`
  128 行 + `ceilometer/volume/discovery.py` 58 行),查服务 API 列资源、产出样本,
  全部工作在 ceilometer 侧,Zun 不用动。数据源就是 §3.3 的 capsule stats,而且
  CPU 本来就是累计值,正好对上 ceilometer 的 cumulative 样本类型。

- **计费看是否占额度(2026-11-01 用户定):** 占着计算额度就收费,没有运行也收;最开始的启动、拉镜像阶段除外;释放了就不收。原来是否有样本取决于 runtime 有没有读数,结果已停止的 docker 容器占着额度不收费,胶囊却在拉第一个镜像时就开始收费。现在 `GET /v1/hosts/{host}/stats` 每个容器和胶囊带 `allocation_counts`:`Creating` 或 `Error` 且没有任何成员启动过、或记录已标 `Deleted` 时为 false,其余为 true;读不到数的对象在 `unavailable` 里带完整描述和 `read_at`。胶囊子容器的行不变,它的分配量算在胶囊里。docker 容器的记录没有 `started_at`,所以跑过的容器后来转成 `Error` 也按没启动过算,不收费。ceilometer 的 `container.cpu/memory/disk`、`capsule.cpu/memory/disk` 按这个字段出样本。

- **无主文件周期清理(2026-11-02):** CNI 锁文件从不删除(在等待者手里删除锁会让两个持有者同时进入),胶囊日志和 hosts 文件在 compute 没收到删除时也留下(比如记录已丢 host,删除只到 API)。`reclaim_orphan_node_files` 每 `[compute] reclaim_node_resources_interval` 秒查一次:文件名是严格的 uuid 格式、本节点没有这个记录、1 小时没写过,且连续两轮都无主才删。读不到数据库就跳过这一轮。存量也靠它清掉。
- **胶囊读数的等待上限(2026-11-02):** `capsule_stats` 改用 `[compute] stats_rpc_timeout`(默认 10 秒),与其他读数调用一致。原来等全局 `rpc_response_timeout`(60 秒),节点重启时每个被查询的胶囊占一个 API worker 一分钟。
- **项目最后一个文件卷的删除(2026-11-03):** `_detach_volumes` 用 `cinder_volume_id` 数映射,文件卷的这个字段是 NULL,查到的是本项目所有没有 Cinder 卷的映射,所以只有项目里最后一个才会再走 `delete_volume`。Local 驱动的 detach 已经删过目录,第二次 `rmtree` 抛 `FileNotFoundError`,而且不受 `force` 保护。异常发生在 `container.destroy` 之前,留下一条没有端口的记录和 Placement allocation,`delete.end` 也发不出。现在只有 Cinder 卷才计数和 `delete_volume`;其他卷 detach 就是全部清理。Local 驱动同时容忍目录已不存在:否则映射留着,重试永远同样失败。emptyDir 和 NFS 的第二次 `_detach` 本来就不报错,NFS 的 Manila 撤销也不再重复调用。
- **卷准备失败不再卡住(2026-11-04):** 读卷状态的异常(比如 `driver_list` 不含所请求的卷种)原来只结束后台任务;挂载失败(比如 NFS 被 `host_dedicated_to_capsules` 拒绝)原来只标记成员容器。两种情况下胶囊都永远停在 Creating,也没有原因。现在胶囊进入 Error 并写明原因。
- **卷失败的原因文本和额度释放(2026-11-04,测试床真实 mount 失败发现):** 原来 Zun 自己的异常原文都给租户看,而 `CommandError` 和 Manila 的拒绝都是 `ZunException`,命令行、节点路径、Manila 响应原文因此进了 `status_reason`。现在只有 `VolumeNotPrepared`(专门写给租户看的文本)原样显示,其余只进日志,租户看到通用文本;NFS mount 失败显示 `The NFS export could not be mounted`。`_fail_container(unset_host=True)` 同时释放 Placement allocation:记录没了 host 就不再占这台节点的额度。等卷、挂卷、磁盘检查都在 claim 的错误处理之前,原来只能等周期回收,而 `host_shared_with_nova=true` 时周期回收不运行,额度会一直占着。
- **Manila 端点可配置(2026-11-06,生产首次真实 NFS 挂载发现):** NFS 卷的 Manila 调用原来写死向目录要 `public` 端点。生产的 public 端点是 `manila.openstack.svc.cluster.local`,节点解析不到,两次建胶囊都在授权前失败(`VolumeNotPrepared`)。现在跟其他客户端一样读 `[manila_client] endpoint_type` 和 `region_name`,默认仍是 `publicURL`;部署里配 `internalURL`。测试用 keystoneauth 自己的目录和查找,旧代码上 internal 和 region 两项失败。
- **版本化通知(2026-11-28,csp-server 要按事件维护容器状态):** 照 Nova 加 `[notifications] notification_format = unversioned|versioned|both`(默认 `unversioned`,就是原来的行为)和 `versioned_notifications_topics`(默认 `versioned_notifications`)。versioned 的 payload 是 `zun_object.*` 版本化对象(`zun/notifications/objects.py`),publisher 是 `zun-compute:<host>` / `zun-api:<host>`,和 Nova 同一个 topic,字段名尽量用 Nova 的(`display_name`、`tenant_id`、`state`、`power_state`、`state_update`、`ip_addresses`)。事件:各操作的 `.start/.end/.error`,新增 reboot、rebuild、kill(只发 versioned,unversioned 不变,ceilometer 读的东西不受影响);`*.update` 带 `state_update` 的旧值,旧值在 `update_container` 的行锁里读出来,因为对象可能是经 RPC 传来的;运行时容器 id 在没有操作进行时被换掉(重启策略、存活探针)发 `*.restart`,判断放在 save 里,所以与驱动无关;原来的 `rebuilt` 不另发 versioned,它所在的 start 已经发了 `start.end`。error 事件进 `.error` 优先级(Kafka 下是 `versioned_notifications.error`,和 Nova 一样);`fault` 只有异常类名和 `reasons.for_tenant` 写好的句子,没有 Nova 的模块名、函数名和 traceback。和 Nova 的差异:没有 flavor(cpu/memory/disk 直接在 payload 上),`power_state` 由状态推导,多了 `container_type`、`capsule_uuid`、`children`、`held`、`exit_code`。六个 payload 类都在对象注册表里,改字段 `test_objects` 会要求升版本。主动停止后驱动立即读一次运行时的退出码写进 `exit_code`(CRI 用 `ContainerStatus`,docker 用 inspect),否则 `stop.end` 和那条 running→stopped 的 update 带的是上一轮的码(生产实测读到 0,之后的同步才变 137);`status_detail` 仍是主人停止的标记,kubezun 读它,不变。docker 路径的周期同步发现容器自己退出时同样先 inspect 读退出码再保存:列表接口只给状态字,不给退出码,原来那条 running→stopped 的 update 带上一轮的码,赶上一分钟内删除就永远发不出真实的码(生产实测 `exit 3` 一直是 0;CRI 胶囊路径本来就读 `ContainerStatus`,没有这个问题)。versioned 的 `*.update` 还会按行锁里读出的旧行判断有没有变化:show 每次都把读到的状态写回,oslo 对象把设成同值也算改动,租户轮询一个运行中的容器原来每次都发一条 running→running;现在状态、task_state、退出码都没变就不发(resize 照发)。unversioned 的 update 不变,ceilometer 读它。版本化通知里原来一直为空的值补上了(payload 版本不变,只是值不再是 null):地址记录在建端口时记下 Neutron 端口的 `mac_address`(`addresses` 每条多一个 `mac_addr`,租户 API 也看得到;kubezun 解析时忽略未知键),已有记录在 zun-compute 启动时按本节点全部端口一次 `list_ports` 回填,全都有了就不调 Neutron;`ip_addresses[].device_name` 取胶囊 `cni_metadata` 里 VIF 的 `vif_name`(CNI 插件按这个名字建宿主机侧网卡),docker/kuryr 路径的容器没有这份记录,仍为 null;读 VIF 前先 `os_vif.objects.register_all()`:VIF 里嵌着 os-vif 的 network/subnet 对象,zun-compute 经网络驱动导入过,zun-api 没有,所以 zun-api 接受删除时发的那条 update 原来网卡名是 null(生产 11-29 09:31:48 实测);胶囊成员的记录不写 host(有 host 会被当成该节点的普通容器同步),通知里的 `host` 取所属胶囊的,和查 `capsule_uuid` 是同一次查询;胶囊没指定 runtime 时建沙箱就把实际用的节点默认值(`container_runtime`)写进记录,成员建好时继承胶囊的,租户 API 里 runtime 从空变成实际值。`ip_addresses[].meta` 放地址记录里的 `subnet_id`(`{"subnet_id": …}`,建端口时 Neutron 的回答里就有,不另查;没有就是 `{}`)。成员的 `ip_addresses` 仍为空:成员共用胶囊的网络,填了会把一个地址算成几份,读胶囊的。
- **停止或启动进行中读 stats 回 409,不再是 500(2026-12-04,csp-server 在生产遇到):** 记录还是 Running、task_state 为 `container_stopping`/`container_starting` 时,API 按 Running 放行,而 docker 里的容器已经不在运行,`stats` 回的 `cpu_stats` 没有 `system_cpu_usage`、`memory_stats` 为空,驱动直接取键抛 KeyError,租户拿到 500(生产 zun-api 日志 `Unexpected error: 'system_cpu_usage'`)。现在 docker 驱动发现缺这些计数时抛 `Conflict`(409,"The container is not running, so it has no stats to show; try again once it is."),compute 不再为它打 traceback。测试用 docker 对已停容器的真实回答形状,旧代码上 KeyError。
- **`status_reason` 只给租户看写给他们的话(2026-11-05,生产实测发现):** 创建、启动、删除、重建失败时直接写 `str(e)`,生产上拉不到镜像的胶囊原因里带节点 DNS 地址 `127.0.0.53` 和 gRPC 内部错误串,kata 上命令不存在带整段调用栈,Docker 路径带内部 API 地址。新增 `zun/compute/reasons.py`:匹配结果只用来在写好的句子里选一句,错误原文一个字都不传给租户,原文留在日志。镜像不存在、无权限、仓库连不上、命令不存在、命令无执行权限各有一句,其他按阶段显示通用文本;kubezun 按文本决定是否重试(`pkg/zun/status.go`),所以这些句子不能随便改:`Init container <name> failed with exit:<code>` 不变;沙箱失败固定为 `The runtime failed to start sandbox for this container`(重试),运行时不存在固定为 `This node has no runtime for this container`(不重试),都保留运行时原来的关键词;卷失败仍是 `VolumeNotPrepared` 的文本(重试)。`Invalid` 仍原样显示,它本来就是 API 返回给租户的拒绝。资源不足不再显示节点的可用量。胶囊失败时还在 Creating 的成员同时进入 Error,原来成员一直停在 Creating。
- **allocation 标明归属,回收任务也能在与 nova 共用的节点上运行(2026-11-05):** claim 用 Placement 1.38 写 `consumer_type=ZUN`。`host_shared_with_nova=true` 时回收任务原来完全不跑,释放调用一失败额度就永远占着;现在只回收 Placement 说是 ZUN 的、数据库里又没有的 consumer。nova 的、改动之前写的(unknown)和读不到类型的都不碰,这些仍由运维处理。部署要求 Placement ≥ 1.38。
- **沙箱删掉之后不再被 Placement 拦住(2026-11-05):** `_do_container_delete` 在沙箱删除后,更新 usage 或释放 allocation 失败都会让记录留下,而租户再怎么重试也删不掉这个空记录,它还占配额。现在只记日志,继续删除记录:usage 下次更新时从数据库重算,allocation 由回收任务收。运行时删除失败仍保留记录,那时沙箱可能还在。顺带补上 `AllocationDeleteFailed`:`report.py` 一直在抛这个异常,但它从未定义,抛出时实际变成 AttributeError。
- **胶囊成员的启动记录和失败状态(2026-11-05,kubezun-dev 观察、测试床实测):** 第二个成员的镜像拉不到时,驱动删掉沙箱,胶囊 Error,但已启动的第一个成员停在 Running、`started_at` 为空,且 host 已清空,再没人读它。现在成员启动后立刻记 `started_at`(kubezun 靠它判断 `restartPolicy: Never` 的成员是否跑过),胶囊失去 host 时 Running 的成员转 Error。胶囊保留 host 的失败不动成员。
- **回收 allocation 要连续两轮都判定无主(2026-11-05,读代码发现,未实测触发):** API 先 claim、后写 host,调度中的胶囊有 allocation 却不在节点列表里,一轮就回收会让运行中的胶囊失去额度。回收因此最长延后一个周期。
- **zun-compute 重启接着做已受理的胶囊删除(2026-11-05,测试床实测):** 容器有这段逻辑,胶囊没有。删除进行中服务被停,调用方已拿到 204,重启后同步把胶囊记成 Stopped,记录和 allocation 留下,继续计费。`_resume_capsules` 现在接着删。
- **胶囊有自己的 `/etc/hosts`(2026-11-02):** containerd 把节点的 `/etc/hosts` 复制进每个沙箱,租户能读到节点名和管理地址。CRI mounts 里已有 `/etc/hosts` 时 containerd 不再挂它的副本,所以和 kubelet 一样,每个胶囊生成自己的文件(`cri_hosts_root`,默认 `/var/lib/zun/capsule-hosts`)作为挂载传入,只列 localhost 和胶囊自己的地址,随胶囊删除。写不了就让创建失败,否则容器拿到的就是节点的文件。运行中的胶囊要重建才生效。`/etc/resolv.conf` 没改。
- **通知里的 `held`(2026-11-02):** 计费规则同一条:占额度才收费。容器和胶囊的通知新增 `held`({cpu, memory, disk}),首次启动中、首次启动失败、这两种情况删除时为 null;`cpu`/`memory`/`disk` 仍描述对象本身。`delete.end` 的 `held` 按删除开始时数据库里的记录算,因为手里的副本状态已是 Deleting。ceilometer 的分配样本读 `held`,所以要先上 zun 再上 ceilometer。同时,拉镜像期间来的删除,在拉完后不再启动容器。
- **一个沙箱不能拖垮整机读数(2026-11-02 生产实测发现):** containerd 的 `ListPodSandboxStats` 要么全答要么全拒,加载 runc 沙箱的 systemd 风格 cgroup 父路径(`zun-<uuid>.slice`)时报 `cgroups: invalid group path`,整个调用失败。之前节点上只要有一个 runc 胶囊,这台节点所有胶囊都没有读数,也就不计费。现在整机调用失败时逐个沙箱读,仍被拒的退到容器级读数,这种胶囊没有网络数字。

## 七、container 路径的改动记录(2026-12 起,按时间)

- **创建被拒或调度不到节点时删掉为它按 size 新建的卷(2026-12-05,生产实测发现):** zun-api 在下发到节点之前就按 mounts 逐个在 Cinder 建卷。三种情况下这些卷没人再管、留在 Cinder 里占配额:建卷循环中途失败(下一块超卷配额、按 ID 挂的卷在用)；建完后创建被拒(镜像不存在、指定节点不对等，容器记录会被删)；调度不到节点(容器停在 Error 且没有 host,删除时只删记录，不经节点)。现在三处都调用 `CinderAPI.delete_unused_volumes` 删掉 auto_remove 卷:先等卷离开 creating(Cinder 不让删正在创建的卷，总共最多等 30 秒)，删除失败只记日志、不改变原来的报错。按卷 ID 挂的卷不动。生产实测:一次建 8 块 1G 卷，第 5 块超项目卷配额(10 块),前 4 块留在 Cinder。
- **挂卷中途失败时删掉 Zun 自建、还没轮到挂的卷(2026-12-05,生产实测发现):** 挂卷按 mounts 顺序逐个进行，第一次失败就结束循环，排在后面的挂载点连 volume_mapping 都没写。删容器时按 mapping 找卷，看不到它们，于是按 `size` 自建的 Cinder 卷留在 Cinder 里，状态 available，继续占项目配额。现在 `_attach_volumes` 失败时，除了已经挂过和失败的那一个，其余 `auto_remove` 卷只要没有任何 mapping 就删掉。胶囊把所有成员的挂载点一起传进来，失败成员之后的成员也在覆盖范围内。还被前面成员挂着的卷不在这里删，由随后的 detach 处理。测试在旧代码上 `delete_volume` 调用 0 次。
- **docker 容器的 CPU 硬上限(2026-12-05,用户定):** 新增 `[docker] cpu_hard_limit`(2026-12-05 用户定默认 True;设 False 回到上游 0cb61409 起只发 `cpu_shares` 的行为)。打开后建容器、改规格、docker 胶囊子容器三处都在 shares 之外发 `cpu_quota=cpu×100000`、`cpu_period=100000`(和 CRI 驱动 c0023b88、kubelet 一致;quota 不低于 docker 接受的 1000)。改规格也带上 quota,否则规格改大后旧上限还在。原因:只发 shares 是权重,空闲时容器能用满整机,kata 也因为没有 quota 只给 guest 1 个 vCPU(csp 实测 `nproc=1`、`cpu.max max`)。测试在旧代码上 5 个失败。
- **容器的默认 ulimit(2026-12-13,用户定):** 新增 `[docker] default_ulimits`(列表,写法同 docker:`name=soft[:hard]`,默认空=不改运行时的默认值)。建容器时补上容器自己没写的那几项,自己写了的以容器为准;胶囊的 docker 子容器走同一函数。原因:kata agent 的 service 文件写着 `LimitNOFILE=1073741824`,OCI spec 没带 rlimits 的容器就继承它,启动时按上限逐个关 fd 的程序很慢(生产实测 debian:12 的 `screen` 9.7 秒,1048576 时 0.03 秒)。放在这里而不是改 guest 镜像,升级 Kata 不会悄悄变回去。只对新建的容器生效。生产值 `nofile=1048576:1048576`。
- **胶囊的存储全部放进 VM(2026-12-13,用户定的方向:租户用掉的资源不能超出自己的 Kata 虚拟机;API 1.73,测试床已通过,未上生产):** 共享目录(virtiofs)里每个文件都让宿主付出内存:旧方式写 25 万个空文件,virtiofsd 内存 +211~216 MiB、宿主 slab +265~375 MiB,不受租户任何限额约束。新增 `[volume] guest_volume_runtimes`(默认空=沿用旧方式),列出的 runtime 下:
  - `emptyDir`(磁盘)= 固定大小的 ext4 镜像文件(稀疏),作为磁盘插进 VM;`sizeLimit` 变成真正的上限,没写用 `empty_dir_size`(10 GiB),超过 `empty_dir_max_size`(100 GiB)由 API 回 400(API 的配置里也要列 `guest_volume_runtimes` 才检查)。文件数也有上限(每 16 KiB 一个 inode)。`emptyDir`(Memory)= VM 自己挂的 tmpfs,计入 VM 内存。
  - Cinder 卷 = 宿主只连接不挂载,整个胶囊只插一次,各容器在 VM 内各自 bind(只读只作用于自己的 bind)。`fsGroup` 在 VM 内由 agent 处理。`extend_volume` 通过 `<kata_sandboxes_dir>/<sandbox>/shim-monitor.sock` 让 runtime 通知 QEMU 新容量、agent 在线扩 ext4;VM 没接受就报错(旧方式没挂载时静默返回成功)。空白卷首次挂载仍由宿主 mkfs。
  - 一个挂载点一份登记:`<block_passthrough_source_dir>/<卷 uuid>.mounts/<映射 uuid>`,每次建容器都重写(重启宿主后 /run 为空);带 `sharedInPod` 元数据,⚠️ 只有 fork 的 Kata(`guest-volumes` 分支)认识,上游 Kata 会当成单容器卷。
  - 已经在宿主上的旧目录/旧挂载保持原样,不会中途切换。
  - 新字段:`resources.requests.disk`(容器根目录可写层 GiB,不写用 `default_disk`)、`volumeMounts[].subPath`(在 VM 内解析;`file`/`nfs` 卷回 400,因为在宿主上解析等于让租户选宿主路径)。`volumeMounts[].readOnly` 以前收下不生效,现在生效。
  - ⚠️ 配合 Kata 的 `copy_writable_files = true`:可写的单个文件挂载(/etc/hosts、/etc/resolv.conf、/etc/hostname)改成拷进 VM,否则容器能往里追加把宿主磁盘写满(测试床实测)。拷进去之后宿主上的修改在容器里看不到,所以会被 `update_file` 更新的文件必须只读挂载。
  - 磁盘上限进调度:`capsule.disk` = 各容器的 `disk`(没写按 `default_disk`)+ 每个磁盘型 emptyDir 的镜像大小(含文件系统开销,10 GiB 算 12),由 placement 的 DISK_GB 按节点拦住。以前 emptyDir 和默认可写层都不计,几个 100 GiB 的 emptyDir 就能写满节点磁盘(kubezun-dev 读代码发现)。⚠️ 只在 API 的配置列了 `guest_volume_runtimes` 时计。⚠️ 只有节点上限,胶囊不受项目配额约束(配额只统计 Docker 容器)。
  - `[volume] empty_dir_image_dir`:镜像放哪个目录,默认 `volume_dir`。镜像随租户写入增长,应放在节点输得起的数据盘;CRI 节点上报的磁盘总量也按它所在的盘算。换目录后旧卷留在原处。
  - ⚠️ 上线顺序:默认 runtime 没进 `guest_volume_runtimes` 之前,不能让租户用 `subPath`(胶囊会 Error)。
  - NFS(RWX)现在也在 VM 里挂,见下条。
- **胶囊的 NFS(RWX)卷在它自己的 VM 里挂,经平台的存储网卡,按项目授权(2026-12-13,测试床已通过,⚠️ 未上生产):** RWX 以前是宿主挂 NFS 再 virtiofs 共享进 VM,同样每个打开的文件占宿主一个 inode,和上一条一个毛病。现在 VM 自己挂。
  - **存储网卡**:`[volume] storage_network` 指平台的一张 Neutron 网络,租户看不到也动不了。带 nfs 卷的胶囊在上面多拿一个端口(`device_owner=compute:zun-storage`,在 service 项目,不进胶囊的 `addresses`),`storage_security_groups` 给它(出方向只放服务器:2049,无入方向)。端口的 VIF 随 `cni_metadata` 的 `additional_vifs[kata-stor0]` 下发。
  - **按项目授权(用户 12-13 定:都是租户自己的数据,NFS 本来就是多写的)**:每个项目从 `storage_subnet_pool` 切自己的子网(`storage_subnet_prefixlen`,默认 /24;满了再切一个),子网名 `zun-storage:<项目 ID>` 就是归属记录(Neutron 不接受创建时带 tags)。Manila 对每个 share 只给这个子网加一条 `rw` 的 ip 规则,由租户自己的 token 加;同项目的胶囊建、删都不改规则。只读挂载在 VM 里生效。
  - **网络结构**:Neutron 要求一张网络上的子网都来自同一个池,所以文件服务器在另一张网络上,`storage_router` 把两边连起来;Zun 从路由器在其他网络上的接口推出服务器子网,给项目子网加 host_routes(下一跳=子网网关=路由器)。⚠️ 部署时服务器要有回程路由(子网池→路由器),服务器的安全组要放行整个子网池访问 2049。
  - **租户网络重叠**:租户网络可以和存储网段、服务器网段重叠(VM 里存储网卡在单独的 netns)。宿主 Pod netns 里两块网卡会短暂共存,存储网卡的路由由 zun-cni 加 oif+metric 1000,否则和租户同前缀的直连路由冲突(`File exists`)胶囊建不出来(测试床实测租户网=服务器网 10.222.77.0/24 正常)。
  - **只认本项目自己的 share 和它自己的 export**:驱动用租户 token 问 Manila,export 必须是该 share 的 export 路径之一,share 的 project_id 必须是本项目(否则别的项目设成 public 的 share 也会被授权给本项目);`shareID` 必填。share 所有者自己加的规则是所有者的事,不再拒绝。`subPath` 对 nfs 卷放行,在 VM 内解析。
  - **规则状态**:等规则 active 再挂;规则 error 时撤掉重加一次(否则该项目一直挂不上);两个胶囊同时加同一条规则时后一个的 400 视为已有。
  - **回收**:删胶囊只删端口。周期巡检(`reclaim_node_resources_interval`)删“胶囊已不存在”的存储端口(不看 host 绑定和状态);项目在 Keystone 明确 404 之后,先撤销该项目所有 share 上对该子网的规则并确认生效,再从路由器摘下、还回子网池(地址会被分给别的项目)。Keystone 答不上来就留着。同项目几个胶囊同时首建可能各切一个子网,无害。
  - **停不下来的 VM**:进程握着一个服务器已失联的 export 上的锁时不会退,sandbox 的 stop 和强制 remove 都卡在它上面。stop 超时后按名字(QEMU 参数 `sandbox-<id>`)杀掉 VM 进程,再重试 remove。
  - **guest 内核**:加了 NFSv4 客户端(Kata fork `configs/fragments/common/nfs.conf`,config 版本 209)。不带服务器、不带 v4 以下、不带 Kerberos。
  - **测试床实测**:同项目两个胶囊共用子网和一条规则、删一个规则保留、跨路由器挂载、只读、租户网与服务器网重叠、删项目后巡检撤规则还子网,全部通过。攻击测试(按端口 /32 授权时做的):特权胶囊看不到存储网卡、kata-agent 和别的 netns;存储网上出方向只有 2049;胶囊之间不可达;未授权地址被服务器拒绝;伪造源 MAC/IP 被 OVS 端口安全丢弃。挂载带 `nosuid,nodev`。生产 Ganesha 上按子网授权由 manila-dev 小规模验证过(2~4 秒 active、撤销后已挂载客户端 Stale file handle)。
  - ⚠️ **生产前置**:① Kata CI(`build-kata-deploy.yaml`)要改成编译带 NFS 的内核;② 生产 Ganesha 是单实例宿主机网络,地址会随节点变,要先固定(manila-dev 在处理),再定存储网怎么接到它(路由器内部接口,不能 SNAT);③ HA 演练。
- **胶囊的 NFS 按证书身份授权,经节点本地链路到文件服务器(2026-12-14,测试床已通过,⚠️ 未上生产):** 上一条按项目子网授权的做法要求存储网对文件服务器可路由且不经 NAT,每个带 NFS 的胶囊还要多一个 Neutron 端口。现在服务器(打了补丁的 NFS-Ganesha,`Clients = tlsid:URI:urn:openstack:project:<项目 ID>`)只认 TLS 客户端证书里的身份,不认来源地址,两种做法并存,由配置选择。
  - **开关**:`[volume] storage_tls=true` 走证书身份;`storage_link_cidr` 给出节点本地链路的地址段(必须同时开 `storage_tls`,否则启动报 `storage_link_cidr needs storage_tls`)。不配这两项就是上一条的做法。
  - **节点本地链路**:VM 的存储网卡不再是 Neutron 端口,而是节点上的一对 veth(宿主端 `zst*`),zun-cni 建,出口在节点上做 NAT 到 `storage_server_address:storage_server_port`。不向 Neutron 要任何东西,胶囊数量不受端口数限制。节点对这些网卡的规则在 `table inet zun_storage`:只放行到文件服务器端口的转发,其余转发和所有进节点本机的包都丢;节点这端在启用前设 `disable_ipv6=1`。⚠️ 最初是 `table ip`,不管 IPv6:节点这端会自动带 fe80:: 地址,测试床实测从对端经它能连上节点的 22、10250、111(kubezun-dev 12-14 读代码发现,`13b75561` 修;旧表在下一次建链路时删掉)。所以真正的连通要求是**计算节点能连到文件服务器的 2049**,租户的 Neutron 网络不需要能到。
  - **证书由 Manila 签**:私钥在 VM 里生成,不出 VM;Zun 只拿到 CSR。对胶囊要挂的每个 share,Zun 先确保有一条 `cert` 类型的访问规则(`access_to = URI:urn:openstack:project:<项目 ID>`,已有就复用,从不撤销,规则 error 时留着不动),再调 Manila 的签发接口(`POST /v2/share-access-rules/{id}/action`,微版本 2.100,`issue_certificate`,fork 分支 access-certificates)。Zun 核对签回来的证书:公钥等于 CSR 的公钥、SAN URI 只有本项目身份、有效期没到续期线,否则不用。服务器 CA 取 Manila 返回的 `ca_certificates`。创建时用租户 token,续期和重建时用 Zun 的服务账号。
  - **本地签发(仅测试)**:配了 `storage_tls_ca_cert`/`storage_tls_ca_key` 时 Zun 自己签,不问 Manila;`storage_tls_server_ca` 给服务器 CA。生产不用。
  - **续期不断 IO**:有效期 `storage_tls_cert_days`(默认 90),剩余不足 `storage_tls_renew_days`(默认 60)时续,每 `storage_tls_renew_interval` 秒(默认 3600)看一次。同一把私钥、同一份 CSR 重新签,只换证书文件;经 Kata shim 管理接口 `POST /storage-tls` → agent `UpdateStorageTls` 送进 VM(agent 拒绝任何含 `PRIVATE KEY` 的内容)。guest 里的 tlshd 每次握手重读证书文件,已建立的连接不受影响。Zun 在 sandbox 登记(`mountInfo.json`)里只留三个非机密键:`zun.tls.request`(CSR)、`zun.tls.expires`、`zun.tls.rules`。每次巡检打一行汇总:`Storage certificates: N good, the first runs out in D days; M not renewed`;单个失败打 ERROR(带胶囊 UUID、到期时间、原因),到期记录不动,下次再试。
  - **给租户的失败原因(kubezun 按原文逐字比对,改之前先通知 kubezun-dev)**:`The certificate for a shared volume could not be obtained`(可重试:Manila 不通、401/408/409/429/5xx、规则未 active 等一切未列为永久的情况);`The certificate for a shared volume was refused`(永久:400/403/404/501);`A shared volume is on a file server that containers cannot mount from`(share 的导出地址不在 `storage_tls_export_hosts` 里,在要规则之前就拒绝)。细节只进日志。
  - **`storage_tls_export_hosts`**:认证书的文件服务器地址列表,空=不检查。生产有两个 Ganesha(旧的按地址授权,给它加 cert 规则会 error),所以生产要填新的那个地址,让落在旧服务器上的 share 得到明确的原因而不是挂载超时。
  - **Manila 端点**:`[manila_client] endpoint_override`,给够不着目录里端点的计算节点用。
  - **实测(测试床 node-06,Kata fork guest-nfs-tls `4968bd79d`)**:到期记录改成 +1 天后 47 秒内续上(间隔设 45 秒),每 0.2 秒一次的写入序号不断、最长间隔 1 秒;随后把服务器换成只信新 CA 并重启,重连成功、握手失败 0 次、最长间隔 3 秒。与 Manila 联调(Manila `df5462970`):胶囊 25 秒 Running,90 天证书,mTLS 读写正常;服务账号续期 40 秒完成;Manila 不通时新胶囊 2 秒内报错、在跑的胶囊不受影响、每次巡检报 ERROR、恢复后 47 秒续上;两台机器 25 分钟的日志、Zun 库 592 行、节点文件里 `PRIVATE KEY` 出现 0 次。
  - ⚠️ **重建不重新核对导出地址**:export 属于本项目的 share 这件事只在创建胶囊挂卷时向 Manila 核对一次。sandbox 重建(VM 死了、zun-compute 重启接手)直接用记录里的 export 重新登记并重新签证书,不再问 Manila 这个 export 还在不在。share 被管理员迁到别的后端后,旧地址挂不上,重建会失败;不会挂到别人的数据上,因为服务器按证书身份授权。恢复办法是用新的 export 重建 Pod。
  - **重建失败看得见原因(`21c02069`、`b46e6070`)**:沙箱死后由巡检发起的重建失败时,原来只把胶囊改成 Stopped、不写原因,每轮巡检重试,租户和 kubezun 都看不出要不要自己动手。现在写 `status_reason`(`reasons.for_tenant(e, NOT_REBUILT)`,原始错误只进日志),状态仍是 Stopped(不能改 Error:kubezun 把 Error 当终态)。原因保留到胶囊重新 Running 才清:重建走完时清,或沙箱已起、由巡检逐个把容器拉起后在汇总处清;进入 REBUILDING 和 init 容器跑完时都不清,否则每轮来回变。VM 的私钥从登记写好起,不论之后哪一步失败都从节点上抹掉(原来只包住 RunPodSandbox 一个调用)。
  - **VM 启动中 zun-compute 重启(`5ae79100`)**:沙箱 ID 还没记下的胶囊原来按"创建失败"处理,kubezun 不重试,裸 Pod 永久 Failed。什么都没跑过,重来是安全的,现在报 `The runtime failed to start sandbox for this container`,kubezun 认这一句会重建。
  - ⚠️ **已知限制**:证书已过期并被服务器拒绝的期间,如果服务器又恰好重启,换上有效证书后写入仍然挂住(手工起的 QEMU 上复现 3 次,≥3 分钟;同一服务器的第二个挂载正常;内核侧原因未查明)。服务器不重启时换上有效证书约 11 秒恢复。正常续期(证书一直有效)不触发。恢复办法是重建 Pod。所以续期失败的告警必须有人接。
  - **文件服务器重启后的停顿是 NFSv4 宽限期(12-14 测试床,恢复后端 rados_cluster 与生产相同)**:所有客户端都回来时宽限期提前结束,Pod 里写入停约 15~18 秒;只要有一个没正常卸载就消失的客户端(Ganesha 默认把它的记录留 24 小时),就等满 90 秒,写入停 104~106 秒。残留只来自非正常结束(杀 VM、节点断电、断网时删除);正常删除时 agent 先卸载再关机,服务器上的客户端记录约 0.2 秒内消失(测 1 次,没有正在写的数据)。一条残留只拖慢下一次重启,随后随旧记录清掉。节点宕机、重新调度的时间要另加。
  - **每台新 VM 第一次挂载握手先失败一次**:agent 启动 tlshd 后不等它就绪就 mount,靠重试约 1 秒后成功,服务器上留一条 `unexpected eof while reading`。不影响使用;告警不能按单条握手失败报。待改进。
  - **验收(kubezun-dev 12-14,从 Pod 里实测,Zun `13b75561`,手工构建的 guest 镜像)**:存储验收 39/0(共享类用证书版,含 2 万个文件、fsGroup、subPath、只读、在线扩容);租户隔离(不用 TLS、无证书、自签冒名证书、别的项目的真证书都读不到别人的 share,拿别人的规则要证书 404);杀 QEMU 104 秒恢复、地址不变;重建连续失败 5 轮沙箱/QEMU/zst*/nft/netns 不增加、私钥每轮 1 秒内抹掉、解除后自恢复;带卷写入时重启 zun-compute 和 zun-cni-daemon 最长停 2 秒;续签三轮写入序号连续(第三轮在 Ganesha 起来后 1.2 秒续签,客户端换好证书后在宽限期内恢复,停 18 秒);`storage_tls_export_hosts` 不含该地址时新 Pod 3 秒 Failed、share 上不留规则,在跑的不受影响;文件锁跨 Ganesha 重启不丢。
  - ⚠️ **未做/未定**:① 计算节点直接用 Zun 的服务账号向 Manila 要证书,被攻破的节点可以替任何项目要(是否改成经控制面代理、用专门的账号,待用户定);② 客户端 CA 与服务器 CA 是否分开,待用户定;③ 汇总日志还没接告警;④ 没有 CRL,证书只能等到期;⑤ 没有实测的:`could not be obtained` 那一句(Manila 不通时在挂卷核对导出那一步就失败,报的是通用的卷准备失败,同样会被重试;这一句只有单元测试)、证书真正过期、计算节点重启、CI 构建的 guest 镜像(Kata 4.4.0)、distroless/特权容器、nft 表被删后重建、IPv6 服务器、多个服务器地址、删除时有大量未写完数据或服务器不可达。IPv6 的规则只在宿主网卡层面测过,没有从 VM 内部发包验证。
  - ⚠️ **生产前置**:① guest 镜像要带 tlshd(ktls-utils ≥1.3.0;0.9 没有 `x509.truststore`)、带 TLS 的内核(Kata fork `nfs.conf`,config 版本 210)、含 `UpdateStorageTlsRequest` 的 `allow-all.rego`(只换 agent 二进制续期会报 `policy check`);② 确认每台计算节点能连新 Ganesha 的 2049;③ `storage_tls=true`、`storage_tls_export_hosts`、`storage_server_address`/`storage_server_port`、`storage_link_cidr`。
- **Placement 拒绝分配时换下一台节点(2026-12-13,kubezun-dev 并发测试发现):** report client 抄自 nova,按状态码判断 409 是“满了→换节点”还是“并发冲突→重试”,但 Zun 的 keystoneauth adapter 默认遇到 4xx 就抛异常,这些分支从来走不到:同时创建的容器撞上同一台,直接 Error,哪怕别的节点有空位。`clients.placement()` 现在传 `raise_exc=False`,与 nova 一致。Docker 容器走同一段代码,同样受益。
- **CRI 路径每个容器有自己的 PID 空间(2026-12-13,kubezun-dev 发现):** CRI 不设就是全 Pod 共享,1 号进程是沙箱的 pause,租户在任一容器里 `kill 1` 整台 VM 退出(实测约 135 秒才重建),容器之间还能互相看见、互发信号。kubelet 对 v1 Pod 显式设 CONTAINER,现在 `_get_sandbox_config` 和 `_linux_security_context` 也都设。业务进程变成自己的 1 号,内核会忽略它没装处理函数的信号;Kata 的 agent 对这种进程把 SIGTERM 换成 SIGKILL,停止不会等到超时(测试床实测 0 秒),其他 runtime(runsc/crun)未测。容器里 `kill -9 1` 无效,单个容器停掉只重建它自己,VM 不变(测试床实测)。已在跑的容器到重建时才变。没有 `shareProcessNamespace` 字段,要共享得另加。
- **胶囊 `update_file` 必定 404(2026-12-13,kubezun-dev 发现):** 按胶囊 uuid 查映射,而映射记在成员容器名下;查到之后还有第二个缺陷,校验装饰器丢掉 `contents` 参数。两个都修了。同一路径上不同成员挂的是不同文件时回 400。
- **kata 容器的 Cinder 卷块设备直通(2026-12-05,用户定):** 新增 `[volume] block_passthrough_runtimes`(默认空=全部沿用宿主机 mount+bind,与上游一致;生产配 kata 运行时)、`kata_direct_volumes_dir`、`block_passthrough_source_dir`(默认 `/run/zun/block-volumes`,必须在 tmpfs 且 dockerd 看到同一路径)、`block_passthrough_release_timeout`。列出的运行时下,普通容器(胶囊成员除外)的 Cinder 卷宿主机只连接不 mount:在 Kata direct-volumes 目录按 bind 源路径的 base64url 写 `mountInfo.json`(`volume-type=directvol`,runtime-rs 只认这个),容器用 docker `Mounts` 的 bind 指向该源目录,Kata 把设备热插进 VM 由 guest 内核挂载。原因:宿主机内核不再解析租户可写的文件系统(先挂给虚拟机写恶意 ext4 再挂进容器),也不再绕 virtiofs。fail closed:源目录在 tmpfs,重启后不存在时 dockerd 拒绝启动(`Mounts` 不像 `Binds` 会自动建空目录,12-05 实测),start/reboot 前都重新连接并重写登记;卷首次挂给该容器、且 `blkid -p`/`wipefs -n` 都无签名时宿主机 mkfs(不 mount),Zun 自建卷和按 ID 挂的卷一样(12-05 起，与上游"挂不上就 mkfs"对齐，但有任何签名的卷不动，比上游少了格式化掉别种文件系统的风险);卸载先等 /proc 里无进程打开设备(需 hostPID)再删登记、最后断开。已在宿主机 mount 的老卷(挂载目录存在)保持原路径,不会被改判。限制:不支持在线扩容 guest 文件系统;单卷限速按 Cinder 卷类型的前端 QoS(2026-12-15 起,见 §七同日"直通卷按卷类型 QoS 限速")。⚠️ 停止和删除时 guest 还没写回卷的数据会随 VM 被杀而丢,修法见 §七 2026-12-14 `cri_stop_timeout`、2026-12-15 "docker 路径上直通卷的容器不让 dockerd 杀"。12-05 zun-worker5 手工 PoC 通过(guest `/dev/sda` ext4、宿主机未 mount、stop/start/restart 数据在)。
- **直通卷路径上的 docker cp(2026-12-10,Portainer 测试发现):** dockerd 的 archive 在宿主机上做,直通卷在宿主机上只是代表它的空目录(bind 源,tmpfs)。原先:`put_archive` 到卷路径把文件写进宿主机内存(无配额,租户可写任意大小),返回成功但容器里看不到;`get_archive` 卷内文件报不存在;删容器时 `unregister` 用 `rmdir` 删 bind 源,目录非空报 `OSError 39`,detach 中断,卷永久 in-use。现在三层:①docker 驱动 `get_archive`/`put_archive` 先查路径,落在直通卷挂载点上或其下的拒绝(400,报错写明是卷),put 到上层目录时逐个看 tar 成员;②`register` 把 bind 源设成 immutable(ioctl `FS_IOC_SETFLAGS`,tmpfs 需内核 ≥6.0;经容器内符号链接绕到卷路径的拷贝靠这层拒绝;设不上只告警);③`unregister` 先去掉 immutable 再连内容一起删 bind 源(不跟符号链接)。已在跑的容器要到下次 start 才会被设成 immutable。真正把文件拷进直通卷(在 VM 里跑 tar)未实现。
- **挂载项可选 Cinder 卷类型(2026-12-10,API 1.64,senlin-dev 为 csp 容器伸缩组选盘类型提的):** `POST /v1/containers` 的 mounts 每项可带 `volume_type`(类型名或 ID),只对 type=volume 且给 size(新建卷)的项有效,建卷时传给 Cinder;不带就是 Cinder 默认类型,和以前一样。类型不存在时 Cinder 同步拒绝,API 回 400,本次请求已建的卷由 `delete_unused_volumes` 清掉。带 `source`(已有卷)或 type=bind 的项带它一律 400(不是忽略:已有卷的类型不会变,悄悄忽略等于给了一块没要的盘)。低于 1.64 的请求带它 400。胶囊没加。
- **容器更新可以改标签(API 1.63,2026-12-08):** `PATCH /v1/containers/{id}` 新增 `labels`,整体替换容器的标签(给空对象就是清空),值必须是字符串。起因:senlin 把节点"移出集群但保留实例"(senlin 22.0.39 的 `del_nodes` + `abandon`)时,要把自己写在容器上的 `cluster_id` / `cluster_node_id` / `cluster_node_index` 和 profile 带上去的分组标签(如 `metering.server_group`)摘掉,否则移出去的容器还会被按标签列出、被计量按组统计;而 Zun 原来建完容器就不能改标签。改的只是 Zun 记录里的标签——API 返回、`labels=` 过滤、计量上报(`metering.*`)、反亲和权重读的都是它;运行时(docker / containerd)在创建时拿到的那份不变,也改不了。只改标签时不检查容器状态(Error 的容器也能改,它只动记录);和 cpu / memory 一起给时,标签在 API 里先存,其余照旧交给节点。低于 1.63 的请求带 `labels` 直接 400,不静默生效。单测 4 个(`test_patch_labels*`)。
- **运行时自己删掉的容器(`--rm`)立刻释放卷(2026-12-10,DaaS Windows 客户端测试发现):** `auto_remove` 的容器一退出就被 docker 自己删掉，Zun 的记录由先发现的一方(GET 触发的 show，或每 60 秒一次的状态同步)标成 `Deleted`，再等 `delete_unused_containers`(又一个 60 秒周期)才真正删除并 detach。这段时间卷一直挂在一个已经不存在的容器上，同一块卷的下一次 `run --rm -v` 被拒("volume is still in use")，实测要等 100 秒以上。现在标成 `Deleted` 的同时就调 `Manager.release_volumes_of_removed`:在容器的锁里重新读记录，确认仍是 `Deleted` 且没有操作在进行，然后只做 `_detach_volumes`(含删除随容器自建的匿名卷)。**记录不动**，仍由原来的周期任务删除——调用方(DaaS 的 `wait`)靠这条 `Deleted` 记录读退出码和启动失败的原因，提前删记录会把 `docker run --rm` 的退出码变成 0。每个容器只释放一次(内存里记 10 分钟)。副作用:记录在被删除前的一小段时间里是"Deleted 且没有卷";释放失败只记日志，之后的删除照旧再 detach 一遍。docker 驱动的同步在节点上一个容器都没有时直接返回(原有行为)，那种情况仍靠 show 或周期任务。
- **运行时自己做的事:重启次数、是否 OOM、退出时刻,以及通知里的原因(2026-12-11,API 1.65,设计见 openstack-daas `doc/design/container-runtime-events.md` 第一步):** 进程自己退出、被重启策略拉起、因内存用尽被杀,这三件事原先谁也说不清:重启次数只在 docker 里;策略重启那一轮的退出码读成 0(docker 把正在被重启的容器也报成 `Running`,而退出码只在"不在运行"时读);退出时刻只有 `status_detail` 里的"n 秒前";versioned 的 `container.update` 只给新旧两个状态,让读者自己推是哪种。改动:
  - 容器记录新增 `restart_count`、`oom_killed`、`finished_at`、`sequence`(迁移 `c4d8e2f6a1b3`,全部可空);前三个经 API 返回(1.65)。
  - docker 驱动在读状态时一并读:`RestartCount`;`FinishedAt`(到微秒);`OOMKilled`——docker 说是就信,说否只在它看得见的运行时(runc)才算否,kata 留空(2026-12-11 生产实测:`-m 128m` 下 `tail /dev/zero` 以 137 结束而 `OOMKilled=false`,OOM 发生在 VM 里)。被运行时拉起后 `started_at` 改成 docker 的 `StartedAt`。`Restarting` 状态下也读退出码。
  - 60 秒状态同步:状态变了就问一次 docker(原先只在变成非运行状态时问);有重启策略且状态仍是 Running 的容器每次都问,发现重启次数变了才保存。
  - versioned 通知:`ContainerActionPayload`/`ContainerUpdatePayload`/`ContainerStateUpdatePayload` 升 1.1。负载新增 `occurred_at`、`finished_at`(字符串,ISO 8601 UTC 到微秒;`DateTimeField` 只写到秒)、`restart_count`、`oom_killed`、`health`、`sequence`;`state_update` 新增 `reason`:`operation`(有任务状态,写前或写后)、`exited`、`oom`、`restarting`(进程退了、运行时即将拉起)、`restarted`、`health`、空。取值只增不改义。`restart_count`、`oom_killed`、`health` 的变化也触发 update。旧格式通知不变。
  - `sequence` 在 `update_container` 的行锁里编号:状态、任务状态、退出码、重启次数、OOM、健康、规格任一真的变了就加一。通知没有 key、主题多分区,同一容器的消息靠它排先后。
  - **stop 之后的退出只算 stop**:原因按"写之前这一行是什么"判,而那是在写锁里读的——stop 做完时已经写成 Stopped,之后再看运行时不会有变化,也就不会再发一条 `exited`。
  - **对象版本号没有升,故意的**:`Container` 仍是 1.52、三个 capsule 对象仍是 1.10。实测一个较新的小版本会被对端直接拒绝(`IncompatibleObjectVersion`,没有可问的 backport),而 zun-compute 是逐节点滚动的,升级期间 API 与未升级节点之间的请求会全部丢失。版本号不变时,旧的一侧只读它认识的字段,新的一侧把没收到的字段当未设置(读取处已处理)。同时改了 `ZunObjectSerializer`:没有 indirection API 时,同主版本、较新的小版本按本地版本读入——所以**下一次**加字段可以正常升版本号。嵌套在别的对象里的较新版本对象不经过这条路,仍会被拒。
  - **还没有的**:节点仍不监听 dockerd 的事件,所以没人在读的容器最迟晚 60 秒才发现(第二步);那种情况下若整轮重启都落在两次同步之间,`restarted` 那条带的是更早记录的退出码;kata 的 OOM 没有来源;capsule(CRI 驱动)这四个字段不填。
- **节点监听运行时的事件(2026-12-11,设计第二步):** 容器记录原先只在两种时候更新:60 秒一次的状态同步,或有人读这个容器。没人在读的容器自己退出,最迟晚一个周期才被发现(实测 61 秒);两次同步之间开始并结束的一轮策略重启根本看不出来(`on-failure:2` 实测只报了一次)。新增 `zun/compute/runtime_watch.py`:zun-compute 起一个线程订阅本机 dockerd 的事件流(`die`、`start`、`oom`、`health_status`,只看名字以 `zun-` 开头的容器),每听到一件就对那一个容器做一次 `driver.show()` 并保存变化——判断"这是什么变化、发什么通知"仍只在 `save()` 一处。带任务状态的容器不动(那是操作自己的事,stop 结束进程不算退出);别的节点的、正在删的、没有记录的(capsule 的子容器)不动。听到 `die` 时容器已被拉起或即将拉起的,退出码取事件里的 `exitCode`(那时 docker 对运行中容器回答的是 0)。流断了 5 秒后从最后听到的时刻重连;dockerd 重启会忘掉说过的话,所以 60 秒同步保留。`[docker] watch_events`(默认 True)可关。上线前在生产节点实测:事件流空闲 75 秒不断(客户端默认超时 45 秒不作用于流),`start`/`die`(带 exitCode)按预期送达。
- **策略重启的通知:多报、少报、晚到(2026-12-11,DaaS 事件上线后 portainer-test 复测发现):**
  - 多报(e094c493、4517575d):docker 决定重启时就把 RestartCount 加一,新一轮还没起来;这时看一眼被当成 `restarted`。另外,拿着旧查看结果的写入把 Running 写回已退出的容器,也被当成 `restarted`。现在 `restarted` 要求新一轮开始时刻晚于最后一次结束(取本对象和行里较新的那个)。只动了启动/结束时刻的写入也让 `sequence` 加一。
  - 晚到、少报(e7a0f90f):实测 `docker inspect` 在容器被策略重启期间不返回——收尾约 3 秒,新一轮起来约 8 秒(单个 kata 容器),6 个并发时 20–45 秒。`runtime_watch` 原来单线程逐条处理,别的容器的事件全排在后面。改成每个容器一条队列(有事件时才有线程),同一容器内保持先后。
  - **还没解决**:同一个容器内,`inspect` 仍可能被连续几轮重启卡住,那一轮看不到(6 并发实测 6 个里 2 个只报一次);一次结束偶尔报两次 `exited`(中间被旧数据写回 Restarting)。要根治得直接用 docker 事件本身的退出码和时刻来写,而不是事件来了再 inspect。
- **健康检查的记录(2026-12-11,API 1.66):** 容器记录新增 `health_log`(最近 5 次检查:`start`、`end`、`exit_code`、`output` 截到 4096 字符,从旧到新)和 `failing_streak`(迁移 `d7f1a3c5e9b2`,可空),读状态时一并从 docker 的 `State.Health` 读,不同才写。不进通知(这两个字段变了不发 `container.update`)。记录是"上次查看时"的:`show` 会查看,节点每 60 秒和健康结论变化时也会。对象版本号仍不升。capsule 不填。
- **查看类写入只在记录没被别人改过时才写(2026-12-11):** 同步、`show`、事件监听这三处都是"先问运行时、再把看到的写回",而问运行时可能要几十秒。期间别人写了更新的结果,这边再把旧的写回去,记录就倒退了(实测:Running 写回已退出的容器;退出后被写回 Restarting,又报一次 `exited`)。`update_container` 新增 `if_sequence`:在行锁里比 `sequence`,不一致就不写,返回的行带 `zun_refused`;`Container.save(context, if_unmoved=True)` 这时返回 False、不发通知。不是加锁:问运行时期间不持有任何东西。事件监听被拒后重读重问一次(`LOOKS = 2`),同步直接跳过等下一轮,`show` 返回记录里的值。操作类写入不带条件,行为不变。
  - 事件监听同时最多照看 `LINES = 32` 个容器(每个一个线程,可能在等运行时);超出的按听到的先后排队。
  - `save` 是 remotable 方法,签名变了所以对象指纹变了;没有 indirection API,滚动期间无影响。
- **attach 也可以走 wsproxy 的流式通道(API 1.67,2026-12-11):** `GET /containers/{id}/attach?stream=true` 返回 `proxy_url`/`protocol`,和流式 exec(1.59)同一个代理、同一种封口令牌、同一种分通道帧。原因:dockerd 的 attach websocket 只能传字节,客户端没法说"输入结束了"——`tar cf - . | docker run -i … 'tar xf -; …'` 里 tar 一直等到客户端放弃(网关 30 秒)才收到 EOF,之后的输出无处可送(生产实测)。wsproxy 改用 dockerd 自己的 attach 流(HTTP 升级),收到关闭输入的帧就半关闭,输出照常读。无终端的容器 stdout/stderr 分开;结束时的 Status 带容器退出码。客户端离开不停容器。
- **流式 exec 可以带终端、用户、工作目录、环境变量(API 1.68,2026-12-11):** `POST /containers/{id}/execute?stream=true` 多了 `tty`、`user`、`workdir` 三个查询参数,请求体可带 `{"environment": {...}}`(放请求体而不是地址:地址会进访问日志,环境变量里常有口令)。原因:流式 exec(1.59)建 exec 时写死 `tty=False`,`docker exec -it c sh` 进去没有提示符、`vi`/`top` 起不来(生产实测 `tty` 返回 not a tty);exec 也没法指定用户、目录、环境变量。带终端时 wsproxy 以 `Tty: true` 启动 exec、输出不拆帧原样转发;终端大小用已有的 `execute_resize` 加返回的 `exec_id` 调。四项都只对 `stream=true` 有效,否则 400;CRI 驱动的容器拒绝。只有请求里带了这些才会传给节点,所以滚动期间旧节点收到的请求和以前一样;**先滚 zun-compute 再滚 zun-api**。
- **容器创建后可以改重启策略(API 1.69,2026-12-11):** `PATCH /v1/containers/{id}` 多接受 `restart_policy`,形式与创建时相同(`{"Name": "unless-stopped"}`,`on-failure` 可带 `MaximumRetryCount`;`null` 和 `{"Name": "no"}` 都表示没有策略)。原因:更新接口只接受 cpu、memory、swap、name、auto_heal、labels,`docker update --restart` 和 Portainer 容器详情页的重启策略表单只能被网关拒绝,要改策略就得重建容器。做法:API 按创建时的规则校验(`always`/`unless-stopped` 不能带重试次数),`auto_remove` 的容器除 `no` 以外的策略一律拒绝(docker 自己也拒绝);该字段和 cpu/memory/swap 一样经 compute 到驱动,docker 驱动把它放进 `update_container(restart_policy=...)`,运行中或已停止的容器都立即生效。只改重启策略时 compute 不发 resize 通知(容器的计费量没变)。没有数据库迁移,对象版本没变。同一轮还带上了 `e0e657a0`(exec 的工作目录不存在时报错带目录)。
- **容器启动之前就能以流的方式接上(API 1.70,2026-12-12):** `GET /v1/containers/{id}/attach?stream=true` 现在对 `Created`、`Stopped` 的容器也应答(不带 stream 的 attach 仍只给运行中的)。原因:只能在运行之后接上,启动到接上之间的输出就丢了——`docker run -it` 没有首个提示符,`run -it … echo hello` 这类很快结束的命令什么都看不到,`start -ai` 失败;1.67 的 `logs=true` 补不回提示符,因为 dockerd 的日志按换行切分,没有换行的提示符不进日志。做法:dockerd 本来就接受对未启动容器的 attach;zun-api 在封好的 token 里写 `before_start`,wsproxy 见到它就在应答 websocket 升级**之前**接到 dockerd,所以客户端拿到应答后再启动容器,不会漏任何输出,也不带以前运行的输出。节点侧(zun-compute)代码没改,无迁移。
  - 令牌不是一次性的(exec 靠"docker 的 exec 只能启动一次"防重放,attach 没有这个性质):在 `exec_token_ttl` 内可重复连接,持有者本来就能再要一个。
  - 只有 docker 驱动有;`DockerAttachStream` 在 `zun/websocket/exec_stream.py`,目标类型 `docker-attach`。
- **创建失败不再留下端口(2026-12-12):** 端口先于 dockerd 建容器之前建好,而失败的记录不带 host,删它到不了节点——dockerd 拒绝的每次创建都留下端口、占着地址,那个网络从此删不掉。现在 `create()` 失败时在节点上就地收回(`_undo_create`):端口(租户自带的只解绑)、已建出的容器、resolv.conf、节点上没人用的 docker 网络;收不回只记日志,报出去的仍是创建失败的原因。
- **`Restarting` 的容器可以停(2026-12-12):** 以前只有 `Running` 能停,重启策略不断拉起的容器停不掉,只能强制删。
- **启动之前就能设终端大小(API 1.71,2026-12-12):** `POST /v1/containers/{id}/resize` 现在也接受 `Created`、`Stopped`;大小记在节点的内存里(最多 256 个),启动时立刻设上。原因:start 要接好网络、存完记录才应答,比进程开始晚约 2 秒,进程一开始读到的大小是 0。
- **挂载路径非法有了说明(2026-12-12):** `reasons.MOUNT_PATH_INVALID`。
- **卷可以等到启动时才挂接(API 1.72,2026-12-12):** `POST /v1/containers` 的 mounts 项(给 `source` 的卷)可带 `attach_at_start: true`,创建时只登记、不占用,第一次启动(或 restart)时才挂接。原因:compose 换容器的顺序是"建新的 → 停删旧的 → 启动新的",创建时就占卷导致带卷的服务改不了。
  - 标记存在 volumes 表 `contents` 的 JSON(`{"attach": "start"}`)里,不加字段:加字段要升对象版本,滚动期间旧节点会收不到请求。无迁移。判断都在 `zun/volume/at_start.py`。
  - ⚠️ 还没挂上的登记(`waiting`)绝不能走 detach:卷此时可能正挂在别的容器上,detach 会把人家的挂接拆掉。`_detach_volume` 走 `forget`(只清本机的 bind 源);`_volume_connection_keep` 不算它;服务重启的 `_remount_volume` 跳过它。
  - 启动时卷被占:API 直接拒绝(占用者正在删除的除外,节点最多等 `timeout_wait_volume_available` 秒);挂不上时容器保持 `Created` 并写明原因,可以再启动,不会变成 Error。
  - 挂上之后和以前一样,一直占到容器被删除,停止不释放。
- **预留被拒不再撤销别人的预留(2026-12-12):** `attach_volume` 里 reserve 失败也会 unreserve,两个容器同时抢一块卷时会把先到者的预留撤掉。
- **配额的检查和占用是一步(2026-12-12,迁移 `e3b8d5a2c7f4`):** 原来先数、再比、后写记录,同一时刻的创建都数到旧值,一起通过(生产上限 3 建出 5 个)。
  - 做法:`create_container(quota_limits=…)` 在一个事务里先改 `quota_locks` 里该项目的行,再数、再写。改行必须在任何读之前(读的快照从第一次读开始),而且必须真的改变内容:Galera 上另一个节点看不到行锁,靠提交时的写冲突让后到者重来(`retry_on_deadlock`)。在两节点 PXC 8.0.45 上验证:40 个并发、上限 10,正好成功 10 个。
  - 改规格(`PATCH` 和 `resize_container`,后者原来根本不查配额)把目标大小记进 `quota_reservations`,计数时取"目标减记录",记录一更新就自动归零;5 分钟过期,操作丢了也不会一直占着。没有直接改容器记录:cpu/memory 的变化要给通知编号,提前写会让节点写回时不再编号。
  - 没写大小的也按默认值算:cpu/memory 先补默认再查;磁盘由节点后补,期间按 `default_disk` 算(有节点支持磁盘配额时)。
  - 只查要增加的资源:已超额的项目可以缩小、可以改重启策略。
  - `create_within` 不是 remotable,也没给 `create` 加参数:那会改对象指纹。
- **一项配额只有一行(2026-12-12,同一迁移):** `quotas` 加唯一约束 `(project_id, resource)`,去重保留最后设置的;原来每改一次多一行,读哪行没有保证。`quota_usages` 补主键,否则 PXC 严格模式拒绝删除,`quota delete` 必定 500;`012a730926e8` 也补了,不然 PXC 8.4 上全新安装在这里失败。

- **流式 exec 在命令不读输入时也能结束(2026-12-14,`1868595d`、`e194d340`):** 命令不读 stdin 就退出时,转发循环原来在等写队列腾出空位,同一个循环又负责读运行时的回复,队列满了就永远卡住,客户端拿不到退出码(`kubectl exec -i` 往 `sh -c 'exit 3'` 灌 3 MB,大约一半会挂住)。现在客户端发来的数据按顺序缓存,只在队列有空位时往下交,不等待;有积压时暂停读客户端,让客户端去等,而不是本进程内存涨。写线程交走一帧后通过一对 socket 通知(原来用管道,流关闭时管道号可能被新会话复用)。另外修了控制台代理发送不完整时把剩余数据插到队首。
- **docker+cri 混合节点上,证书续期和胶囊镜像回收问的是胶囊的驱动(2026-12-14,`52906501`、`781ecf4f`):** 生产节点上容器走 docker、胶囊走 CRI。续期 VM 客户端证书的巡检原来问容器的驱动(docker),它不知道证书,每轮都静默结束:证书不续期、不报错,到期后挂载失效。现在问胶囊的驱动;每轮的汇总行在启用证书时总会输出,便于看出节点有没有在巡检。回收无用镜像原来也只问容器的驱动,胶囊拉的镜像永远不删;现在两个驱动各问各的,一个列不出不影响另一个。测试床两种驱动是同一个,发现不了,是读代码发现的。
- **FORWARD 策略为 DROP 时胶囊仍能连文件服务器(2026-12-14,`d83b385d`、`cc60c07b`):** dockerd 自己打开转发时会把 iptables filter 表的 FORWARD 设为 DROP,存储链路的包在那里被丢,所有胶囊都连不上文件服务器,已有的挂载也卡住。现在节点在 FORWARD 开头跳到自己的链,放行到服务器 NFS 端口的往返包;一次 iptables-restore 事务写入,链不会出现空窗。iptables 的 nft 和 legacy 两个后端都放行(legacy 只在其 filter 表已加载时才去查,避免查一次就加载它)。CNI daemon 启动时和之后每分钟检查一次,不再只在胶囊连接时设置。写规则失败只有在 FORWARD 确实会丢包时才让胶囊失败,否则只报告。生产 zun-worker4-7 的 FORWARD 策略经用户批准只读核对过。
- **放弃的 CNI ADD 就此结束,不占着东西留给下一个(2026-12-14,`958761bf`、`a1c64f84`):** 测试节点上 zun-compute 在两个胶囊启动中途重启,之后几分钟内新胶囊每个失败四次。三个原因:存储链路的文件锁靠关文件释放,pyroute2 进命名空间时 fork 的子进程也持有这个文件,锁一直不放,现在显式解锁,每分钟的巡检也不再等这把锁;ADD 等端口最长 `vif_active_timeout`(60 秒),超过插件等回复的 30 秒,沙箱删了还在等,现在等到插件放弃为止,条目没了、换了沙箱或已拔除就立刻停,DEL 先于 ADD 到时留下标记,让那个迟到的 ADD 停下(只认同一个 containerid,下一个沙箱的 DEL 不会被误认成旧的);pyroute2 打开命名空间带 O_CREAT,迟到的 ADD 会把已删沙箱的命名空间重新建出来并放进存储链路,现在命名空间不存在就报错。已经留下的残留不由这个提交清理。
- **沙箱的停止可以比其他请求等得更久(2026-12-14,`cd4751fc`):** 新增 `[DEFAULT] cri_stop_timeout`(不设=`cri_request_timeout`,与原来相同),只约束 StopPodSandbox 和 StopContainer。原因:停止超过 `cri_request_timeout`(120 秒)时 Zun 会杀掉沙箱的 VM,而 Kata 停沙箱时要先卸载直通给 guest 的块设备,卸载会把 guest 还没写回的数据写回去;卷有限速时这要几分钟,VM 被提前杀掉就丢数据(测试节点上一个没 fsync 的 50 MiB 文件整个没了)。Kata fork 会等卸载最多 600 秒,超时后由 shim 自己停 VM;Zun 这边生产要配 660。
- **沙箱没起来的胶囊不留 cgroup 目录(2026-12-15,`6143d906`):** 胶囊的 pod cgroup 目录在 RunPodSandbox 之前就建好(先写上限),原来只在删沙箱时删它;沙箱没起来就没有沙箱 id,永远不删。测试床一个节点上 zun.slice 下有 24 个空目录。现在创建失败回滚、删除没有沙箱的胶囊时都会释放,尽力而为,不改变创建的报错,也不阻塞删除。
- **连续创建的胶囊按刚放下的量分散(2026-12-15,`b55fb920`):** 空闲内存权重原来看 compute_node 记录,它只随周期任务刷新,一次请求里扣掉的量下一次请求就没了;一口气建 6 个胶囊全部落在同一台。现在调度器把 Placement 分配候选里每个节点的内存容量和已用量交给权重(Placement 在分配的那一刻就记账),拿不到时退回原来的记录。kubezun-dev 依次建 6 个、并发 6 个和 10 个复测都分散了。
- **docker 路径上直通卷的容器不让 dockerd 杀(2026-12-15,`29dad758`、`f6eada9a`、`0325bb24`):** dockerd 的 kill(`docker kill`、`rm -f`,以及 stop/restart 超时后)会在 10 秒后直接 SIGKILL Kata 的 VM 进程,VM 里还没写回卷的数据全部丢失(测试节点实测:50 MiB 整个文件丢失)。新模块 `zun/container/docker/held_stop.py`,容器的运行时在 `[volume] block_passthrough_runtimes` 里并且挂着直通卷时,停止、重启、kill、删除、启动失败和创建失败的清理都走它:
  - 先经 dockerd 发停止信号(`docker kill -s`,只发信号、立即返回);宽限期过后经 containerd 对任务发 SIGKILL(进程死了但 VM 留着,guest 才有机会写回);然后等 dockerd 看到容器结束,最长 `[docker] passthrough_release_timeout`(默认 660 秒),到期才退回 dockerd 的 kill。新增 `[docker] containerd_address`(不设=`[DEFAULT] cri_containerd_address`)、`containerd_namespace`(默认 `moby`)。
  - 暂停中的容器先解除暂停(冻结的进程收不到信号)。
  - `restart always` 的容器能不被拉起,靠的是 dockerd 取消它的 restart manager,而 dockerd 只在收到容器自己的 StopSignal(没设时任何信号都算)时才取消;"手动停止"标记只对 `unless-stopped` 有用。所以标记用容器自己的 StopSignal,没有才用 SIGCONT;调用方指定了别的信号时,在 containerd kill 之前补发一次自己的 StopSignal。实测:设了 `--stop-signal SIGQUIT` 的容器用 SIGCONT 标记,写回一结束就被 dockerd 拉起来了。
  - 容器在某一步之间恰好结束(NotFound、409)不算错误;containerd 的 kill 或补发的信号没有应答时不立刻退回 dockerd 的 kill,而是照样等到释放超时(旧版 Kata 在 1 个 vCPU、正在写回时不应答信号,30 秒超时;Kata 698e50e 起 shim 对已退出的进程自己应答)。
  - 测试床经 zun-compute(docker 驱动 + kuryr,Kata 698e50e,直通卷 O_DIRECT)端到端,每项都在还有 50 MiB 没写回时操作:stop 251 秒、restart 258 秒、kill 253 秒(不被拉起)、stop 途中重启 zun-compute 256 秒、`delete --force` 257 秒,数据全部一致,dockerd 没有一次直接 SIGKILL。
- **删除时网络已断开也继续删(2026-12-15,`ecdd668a`,上游 2018 年起的缺陷,已提 Gerrit 1020710):** dockerd 对断开网络回 500 "is not connected" 时,delete 原来直接返回,容器本身和后面的网络都不处理;强制删除照样删掉记录,容器就留在 dockerd 里没人管。网络加入失败的容器、以及断网之后中断的删除重试都会这样。现在逐个网络断开,没连着的跳过(端口照样由网络驱动释放),然后照常删容器。测试床实测发现:kuryr 拒绝加入的容器 `--force` 删除后留在 dockerd 里,状态 Created。
- **zun-compute 重启后接着做的操作能把结果存下来(2026-12-15,`de5ee1bd`):** 启动时 `_init_container` 只在内存里清掉中断操作的 task_state;接着做的操作拿到锁后 `_caught_up`(`8117cc76`)从数据库读回旧的 task_state,`_update_task_state` 看到已有 task_state 就既不设也不清,也不保存。实测:停止途中重启 zun-compute,容器其实停了,记录却永远是 Running、container_stopping。现在先把清掉的 task_state 存进数据库再接着做(stop、reboot、start、pause、unpause、kill、delete 都是)。另外 `action_finish` 只按 request id 找动作,接着做的操作有自己的 request id,收尾时报 ContainerActionNotFound;现在和 `action_event_start` 一样,context 没有 project 时退回到这个容器最近一条同名动作。

- **直通卷按卷类型 QoS 限速(2026-12-15,用户定,`a5da36c4`):** 直通进 Kata VM 的 Cinder 卷不经过节点的块设备层,节点上什么都限不住它,一个租户的卷能占满节点和集群的 IO。现在 Cinder 在连接信息里给的前端 QoS(`qos_specs`,consumer 为 `front-end` 或 `both`,`*_per_gb` 已由 Cinder 按卷大小算好)写进直通卷的登记文件 metadata,键名 `io.katacontainers.volume.qos.<libvirt 键名>`,Kata fork(fivetime-4.4.0,Nova-Kata-Driver ADR-051)把它变成这一块盘的限速(QEMU `block_set_io_throttle`)。docker 容器的直通卷和胶囊的 Cinder 卷都适用;胶囊同一个卷的每个挂载写同样的值(Kata 只插一次设备,挂载给出不同限速会被拒绝)。和 Nova libvirt 驱动一样只取 libvirt 认的 13 个键(`total/read/write_bytes_sec`、`total/read/write_iops_sec`、对应的 `*_max`、`size_iops_sec`),其他键跳过(Kata 遇到不认识的键会拒绝整个卷);值不是正整数时挂载失败,不让卷不限速跑起来。限速取自挂载那一刻的连接信息:挂着时 retype,要重新挂载后才换。Kata 4.3.1(生产现状)不认这些键,卷照样不限速,要和 Kata 4.4.0 一起上。
  - 测试床 node-04(Kata kata-iso shim b5e3e514,QEMU,卷类型 `zz-qos-ceph`:total_bytes_sec 10485760、total_iops_sec 200):胶囊内 O_DIRECT 1M 写 9.2 MB/s、读 10.0 MB/s,4k 写 200 IOPS;同时读写 5.0+5.0 MB/s(读写合计一个上限,符合"按盘读写合计"的规矩);同一胶囊里不限速的卷 119 MB/s。删除后无登记文件和 bind 源残留。
  - kubezun-dev 走 kubezun PVC 路径复测通过(StorageClass 指向 zz-qos-ceph,租户胶囊,node-04):1M 读 10.6 MB/s、写 7.6 MB/s、4k 写 135 IOPS,都在上限内;普通 ceph 卷对照 30.7 MB/s、4144 IOPS。kubezun 不用改代码。
  - Kata 49893cf 下 node-06 复测(QEMU,cache_direct 开):1M 写 9.4 MB/s、读 10.1 MB/s,同时读写 5.7+4.9 MB/s。写回:卷限 0.2 MB/s,写 50 MiB 不 fsync 后立刻删胶囊,删除用时 281 秒(=50 MiB÷0.2 MB/s,写回受限速约束),同一卷在新胶囊里 sha 一致;删除期间 Kata Task/Stats 报错 0、containerd collecting metrics 0、agent 超时 0(698e50e 时 11/22,49893cf 起释放中的容器由 shim 自己答 Stats)。
  - Cloud Hypervisor(v55.0)和 Dragonball 实测(node-06,Kata 49893cf,直接起 Kata 沙箱,loop 盘,限 10 MiB/s、200 IOPS):CH 写 10.3 MiB/s、读 10.0、4k 187 IOPS;Dragonball 写 10.7、读 10.0、4k 208 IOPS;读写分开的键两者都拒绝(`volume_qos_unsupported`)。两者开机满桶,第一秒多放一秒的量;Dragonball 在 49893cf 上 1M 写稳定后约超 5%(满桶空闲时补桶多加了一整桶),kubezoo-dev 在 Kata `b474aedd3` 修复(`fivetime-4.4.0-b474aed`)。部署规范见部署文档 §7.3.9:卷类型只用 `total_bytes_sec`、`total_iops_sec`。
  - Kata b474aed 复测(node-06,12-15):Dragonball 限 10 MiB/s 写 300 MiB 用 29.03 秒、紧接着写 100 MiB 用 9.97 秒、读 300 MiB 用 29.98 秒,限 200 IOPS 时 4k 写 2000 次 9.0 秒,同时读写合计约 10.2 MiB/s:只剩开机第一秒的预存,不再超额。QEMU 胶囊(经 Zun,生产镜像 a8b0104a)卷限 1 MiB/s,写 60 MiB 不 fsync 后立刻删除,用时 70 秒,同一卷在新胶囊里 sha256 一致,没有回退。生产 Kata 用 b474aed 或更新的版本。
  - ⚠️ 限速在 VMM 上,停止/删除时 guest 写回脏数据也受它约束。写回超过 Kata 等待的 600 秒(脏数据 ÷ 限速 > 600 秒)时,没 fsync 的数据照样会丢:例如限 1 MiB/s 时,脏数据约 600 MiB 就会超出。卷类型的限速定得越低,租户越要自己 fsync(kubezoo-dev 12-15 指出,kubezoo 那边同样如此)。
- **对已退出的胶囊容器 exec 回冲突(2026-12-15,`cc3b765c`):** QEMU 死后记录还显示 Running 的那一会儿,containerd 以 UNKNOWN 拒绝 exec("container is in CONTAINER_EXITED state"),原来日志里带整段堆栈记两次 ERROR、调用方拿到 500。现在流式、交互和普通 exec 都回 `Conflict`(409),其他运行时错误不变。kubezun-dev 在生产镜像验收里发现。测试床实测(杀胶囊 QEMU 后立刻 exec)只改驱动还不够:manager 的兜底 `except Exception` 和 oslo.messaging 的 RPC 服务端各自再记一遍堆栈(3 次调用 255–285 行 ERROR)。`8ac26145` 让 manager 对 `Conflict`/`Invalid` 只记一行 INFO,`e7ec984b` 在 `container_exec`、`container_exec_stream` 上用 `messaging.expected_exceptions` 标出这两类,RPC 服务端只记 DEBUG、照样把原异常回给 API。复测 6 次调用:全部 409,ERROR 0,每次一行 INFO。
- **chart 把 containerd 根目录挂进 zun-compute(2026-12-15,openstack-helm fork `089d333e6`):** CRI 驱动用 findmnt 找 `cri_root_dir` 所在的盘来给胶囊设块 IO 限速;chart 只挂了 docker 的库目录,`cri_root_dir` 用默认值(`/var/lib/containerd`)时每个 Pod 里都找不到盘,限速在所有节点上静默关闭,只有一条 WARNING。现在只要它不在 docker 库目录里,就只读挂进去(HostToContainer)。生产 `cri_root_dir` 在 `/var/lib/docker/zun/containerd`,本来就在挂载里,生产值渲染除随机密钥外无变化。kubezun-dev 在生产镜像验收里发现。
- **chart 把探针辅助程序目录挂进 zun-compute(2026-12-15,openstack-helm fork `95d3a3213`;Zun `a8fb6659`):** kubezun 把 httpGet/tcpSocket 探针改写成在容器里执行 `/.kubezun/probe`,Zun 先在 zun-compute 里检查 `probe_helper_path`(默认 `/opt/kubezun/probe`)再挂进容器。Pod 里一直没有这个目录,检查永远失败,带这两类探针的胶囊一直不就绪、被 liveness 反复重启(测试床实测 5 分钟重启 11 次)。chart 现在只读挂进去(DirectoryOrCreate),`probe_helper_path` 设为空就不挂。hostPath 在没装辅助程序的节点上会被建成空目录,所以 `a8fb6659` 把空目录也当作缺失、照样报 WARNING。辅助程序本身随 kubezun 上线放到节点上;生产目前没有 kubezun,不受影响。kubezun-dev 在生产镜像验收里发现。
- **重建反复以同样原因失败只记一次 ERROR(2026-12-15,`d6eaf68b`):** 胶囊的共享盘被删后取不到存储证书,每轮巡检重建、失败、回到 Stopped,storage_tls 和驱动各记一条 ERROR,永远不停(测试床节点重启后实测)。现在原因和记录上已有的相同时驱动只记 DEBUG,原因变了才记 ERROR;storage_tls 的"暂时取不到证书"改成 WARNING。巡检照样每轮重试,问题解决后自己恢复。
- **探针失败留下 kubelet 事件需要的内容(2026-12-16,`6c26348f`):** kubelet 每次探针失败记一条 Unhealthy 事件(带探针输出),因探针重启再记一条 Killing。kubezun 要照这个发事件,但探针状态里只有连续失败次数(成功一次清零,重启时整个状态被换掉),输出只进 DEBUG 日志。现在 `k8s_probe_state` 里按种类(liveness/readiness/startup)多存:`<kind>_failed_total` 累计失败次数(成功、任何重启都不清零);`<kind>_last_output` 最后一次失败的输出,和 kubelet 一样先 stdout 后 stderr、截到 10 KiB;`<kind>_last_errored` 探针没能运行(此时输出是 Go 风格的 `rpc error: code = … desc = …`);`<kind>_last_failed_at` epoch 秒;因探针重启时 `last_restart_probe` 记 liveness/startup(sidecar 启动探针放弃也记 startup),其他原因的重启去掉它。超时照 kubelet v1.36.3 算失败而不是出错,输出 `command timed out: "<命令>" timed out after <Go 时长>`,时长是探针自己的 timeoutSeconds。和 kubelet 的一处不同:healthcheck 是 64 KiB 的 TEXT 列,JSON 把非 ASCII 写成 6 字节转义,输出转成 JSON 后超过 16 KiB 时从尾部再截,纯 ASCII 不受影响。kubezun-dev 提出(租户看探针要和真 k8s 一样,用户定)。
- **胶囊容器的 command/args 按 Pod 语义(2026-12-16,`352ca74c`,API 1.74):** 原来 command 和 args 拼在一起当镜像的 CMD,带 ENTRYPOINT 的镜像就把 command 当成参数:agnhost 写 `command: [/agnhost, grpc-health-checking]` 实际执行 `/agnhost /agnhost grpc-health-checking`,立刻退出。busybox 这类没有 ENTRYPOINT 的镜像看不出来。1.74 起 command 存为容器的 entrypoint(CRI command,替换 ENTRYPOINT),args 存为 command(CRI args,替换 CMD),各自独立,只有 command 时不用 CMD。低于 1.74 保持拼接:Zun 自己的容器 API 里 command 就是 CMD,已有调用方可能照这个写。这是本 fork 第一个按请求版本区分行为的改动。kubezun-dev 在测试床发现。
- **胶囊容器记下拉镜像和创建的经过(2026-12-16):** kubezun 要照 kubelet 发 Pulling/Pulled/Created/Failed 事件,原来 Zun 只有 `started_at`(接口里的 `created_at` 是数据库行的时间)。现在每个胶囊成员的 `healthcheck` 里多一个 `k8s_lifecycle`,时间都是 epoch 秒:`pulling_at`(拉之前就写库,慢的拉取过程中能看到)、`pulled_at`、`image_size`(字节,拉完问 CRI ImageStatus,问不到就没有)、`created_at`(CreateContainer 返回时)。每次重新运行从头记;拉取失败的 `pull_failed_total`、`pull_failed_at`、`pull_error` 跨运行保留,轮询的人才不会漏。
  - 镜像缓存打开后,IfNotPresent/Never 命中租户自己已有的镜像时记 `present_at`,不记 `pulling_at` 和 `pulled_at`(kubelet 这时只说 "already present on machine")。Never 而没有时,只有 `pull_failed_at`,没有 `pulling_at`。
  - 2026-12-17 起,开始处理一个镜像时总是先记 `pull_queued_at`,已有镜像时也记:排队等拉取名额最长 10 分钟,期间 kubezun 靠它知道节点已经接手,不会把创建判成丢失。
  - `pull_error` 只用 `reasons.py` 里写给租户的句子,不存原文:原文带节点的 DNS 地址。
  - ⚠️ 写库时另读一行、只改这一项,不用 `member.save()`:重启在拉镜像之前就把重启次数加一,一起存下来的话,registry 不通时每次拉取失败都算一次重启,会用光 on-failure 的次数。
  - 不加微版本、不动对象版本,同 `k8s_probe_state`。独立容器(Container API)不记,DaaS 的输出不变。
  - **一并修了:** 拉取超过 `cri_pull_timeout`(默认 30 分钟)或 containerd 中途断开时,gRPC 的报错里没有 pull 字样,租户看到的是 "The container could not be created",kubezun 不把它当拉镜像失败,不重试,Pod 直接 Failed。现在归为 "The image could not be pulled"。
  - **已知未做:** CRI 驱动不看 `image_pull_policy`,每次创建和重启都重新拉(等于 Always),registry 不通时已有镜像的容器也重启不了。
- **探针重启后 `started_at` 记新的启动时间(2026-12-16):** liveness/startup 探针重启容器后,`started_at` 一直停在第一次启动的时间:巡检只有见过退出才重新读它,而这条路径上没有退出可见。后果有两个:kubezun 报的 startedAt 是旧的,也发不出 Started 事件(kubezun-dev 在测试床发现,重启 60 次没变);`initialDelaySeconds` 从它算起,重启后的容器没有启动宽限期,启动慢的应用一重启就被探、被杀,再也起不来。现在重启成功后立即从运行时读。
- **胶囊容器重启按 kubelet 的间隔等待(2026-12-16):** 原来探针一直失败的容器每 2～6 秒重启一次(测试床 3 分多钟 60 次),自己退出的跟着巡检每分钟一次。现在照 kubelet v1.36.3(client-go `flowcontrol.Backoff`):从上次结束算起等 10 秒,逐次翻倍,最长 5 分钟;一次运行结束时距上次重启超过 10 分钟就重新从 10 秒算。和 kubelet 一样,探针杀掉的容器按"再前一次运行的结束时间"判断,所以前两次重启不等。
  - 记在成员 `healthcheck.k8s_restart`:`back_off`(秒)、`back_off_at`、`back_off_until`(只在等待期间有)、`last_termination`(`exit_code`、`reason`、`started_at`、`finished_at`,因探针被停时有 `probe`)。时间都是 epoch 秒。
  - 等待期间容器是停着的:成员 `Stopped` + `exit:<码>`,胶囊随巡检变 `Stopped`,和原来等巡检重启时一样;到点由探针那个周期任务(默认 2 秒)重启,并立即把胶囊改回 `Running`。重启次数在真正重启时才加。
  - 重启失败(例如镜像拉不到)也算一次,同样翻倍等待。
  - **一并修了:** 策略是 `Never` 的容器,探针失败后原来照样重启,现在停掉后不再启动,同 kubelet。
  - 独立容器(Container API)、init 容器、sandbox 重建不变。
- **胶囊容器可以用凭据拉镜像(2026-12-16,API 1.75):** 模板的容器加 `registry`(名字或 UUID,只能是本项目的,管理员也一样),存进已有的 `registry_id`;CRI 的 PullImage 带上它的用户名密码。不动对象版本,不用迁移。
  - 每次拉取都重新读库,重启也是,改密码后下次生效。被引用的 registry 删不掉(外键,409)。
  - ⚠️ 只发给 `domain` 对应的仓库,镜像在别的仓库就匿名拉。`server_address` 必须写成 URL:containerd 拿它的 host 比对,裸域名比不上会把凭据丢掉;Docker Hub 要写 `registry-1.docker.io`。
  - 认证失败归为 "The image could not be pulled: access was denied"。
- **胶囊的镜像可以经租户自己的 Harbor 缓存项目拉取(2026-12-16,`[image_cache]controller_url`,默认关):** 设计见 oci-omnirelay 仓库的 `docs/design.md`。代码在 `zun/image/naming.py`(改名规则,跑对方的共用测试向量)、`harbor.py`(问 Harbor)、`cache.py`(控制器客户端和拉取策略)。
  - 容器记录里仍是租户写的原名,只有节点拉取和 CreateContainer 用 Harbor 地址,所以 API 读回不用还原。
  - 先经 Harbor 按标签取 manifest,选出本节点架构的摘要,再让节点按摘要拉,拉成后记进新表 `image_digest`(项目+架构+镜像名)。⚠️ 不记 index 的摘要:Harbor 会重写 index,上游断开后按上游的 index 摘要拉不到。
  - `imagePullPolicy` 从此生效:Always 按标签;IfNotPresent 按记录的摘要,摘要没了再按标签;Never 只用记录的摘要,并用 artifact API 确认 Harbor 自己有(不能用 `/v2/` 的 HEAD,Harbor 没有时会去上游取)。⚠️ 节点上有没有这个镜像从不作为依据,节点的镜像存储是各租户共用的。
  - ⚠️ 拉取成功后,如果租户的 Harbor 项目里还没有这份清单,Zun 会让 Harbor 把它存下来(`HarborClient.keep`)。原因:节点上已有别的租户拉过的同一份内容时,运行时只取清单、不取层,Harbor 不会因此缓存,这个租户的项目里就永远没有它:Never 启动不了,上游断开后也拉不到。
    - **2026-12-17 改:** 原来只按摘要 GET 一次清单,以为 Harbor 会自己补齐各层。测试床实测(Docker 路径,私有上游)不成立:Harbor 只在等层经过本项目,没有人取层,它等到放弃,什么也没存;上游一断,IfNotPresent/Never 都起不来,尽管节点上有这个镜像。现在 `keep` 先取清单,再经 Harbor 把配置层和每个数据层完整读一遍(内容丢弃),Harbor 随即入库。
    - 不在拉取路径上做:拉取后另起线程,等 `[image_cache]store_after` 秒(默认 180)再查一次,仍没有才读。层本来就经过 Harbor 的那次拉取,Harbor 会自己存,不用再读。同一镜像同时只读一次;读失败下次拉取再试。读完后每 10 秒查一次、最多 3 分钟,看 Harbor 是否真的入库(Harbor 从收到清单请求起只等约 2 分钟,镜像太大读不完可能入不了库):入库记 INFO,没入库记 WARNING,下次拉取再试。读的是本节点平台的子清单(不是 index),走租户自己的 `cache-` 项目和 Zun 的机器人。代价:节点已有层时,每个租户第一次用这个镜像要多传一遍整个镜像。
  - ⚠️ Harbor 入库要 20 秒到几分钟,所以 Never 对 15 分钟内成功拉过的记录也认(`_STORING`);`image_digest.updated_at` 因此每次拉取都更新,Never 本身不更新。
  - ⚠️ API 也必须配 `controller_url`:策略规则 `container:create:image_pull_policy` 默认只给管理员,没配时 API 把普通租户写的拉取策略静默丢掉、一律按 Always(2026-12-16 测试床实测发现)。配了以后胶囊不再查这条规则,因为策略只看租户自己的 Harbor 项目。前提是所有跑胶囊的节点都用 CRI 驱动并且都配了这一项。
  - 容器点名的 registry 按**完整镜像仓库**登记给代理,不按主机:同一主机的不同 deploy token 才不会互相顶替。删 registry 时先撤销代理里的凭据,撤不掉就不删,API 返回 503 并说明镜像服务暂时不可用。
  - **独立容器也走这条路(2026-12-17,DaaS 仓库 `doc/design/image-cache.md`):** Docker 驱动由 manager 的 `_pull_image` 先 `locate`,再让 dockerd 按 `harbor/cache-<项目>/…@摘要` 拉,建容器也用这个地址;CRI 驱动的独立容器和胶囊共用一段代码。glance 镜像和胶囊自己的沙箱镜像不走。
    - ⚠️ 节点上永远按 always 拉:镜像在节点上可能是别的租户拉的。已有的层不会重新下载。
    - ⚠️ 容器的 `image` 可以不带仓库名而由 `registry` 补上,所以 `locate` 要传补全后的 `name`,不能直接用 `container.image`。
    - ⚠️ 清理不用的镜像改为逐个删名字,不按镜像 ID 删:同一镜像有多个仓库名时 dockerd 拒绝按 ID 删,而每个租户都会给它加一个名字。
    - `former_cache_projects`、`former_push_prefix`:旧的公共缓存项目和旧的租户项目,按新项目处理。只认租户自己的旧项目,别人的照样拒绝。
      - `former_push_prefix` 可以写多个(逗号分隔,2026-12-22):租户推送项目改过不止一次名(`daas-<ID>` → `p-<ID>` → `image-<ID>`),旧记录里两种旧名字都要认。现在叫什么始终以控制器返回的 `push_project` 为准,代码里不写死。原来只写一个值的配置不用改。
    - 配了控制器后,API 对 `image_driver=docker` 的容器不再查 `container:create:image_pull_policy`。前提是所有跑容器的节点都配了控制器,所以先换节点再换 API。
    - **`[image_cache]cafile` 改为在系统证书之外再加信(2026-12-17):** 原来设了就只信这一个文件。生产的控制器用集群内部 CA、Harbor 用 Let's Encrypt,只信内部 CA 就验证不了 Harbor。现在把 requests 本来信的证书(`REQUESTS_CA_BUNDLE`/`CURL_CA_BUNDLE`/certifi)和这个文件拼成一个临时文件用，文件改了会重新拼。节点上 containerd/dockerd 拉镜像用的是节点自己的信任，不受影响。
    - **`[image_cache]containers`(默认 true,2026-12-17):** 设成 false 时只有胶囊走缓存,Container API 建的容器照旧按名字拉,API 也照旧对它们查 `container:create:image_pull_policy`。用来先切胶囊:DaaS 的 Docker 容器要等旧镜像迁到 `p-`、网关换版本后才能切(DaaS `doc/design/image-cache.md` 第 9 节),而一个 `controller_url` 原来两条路一起切。判断依据是容器有没有 `capsule_id`,胶囊成员都有。
  - 没配控制器时一切照旧。
- **镜像不能把节点的磁盘占满(2026-12-17,API 1.76):** 容器自己写的文件有磁盘限额,镜像的各层没有,而且所有租户共用同一块盘。代码在 `zun/image/guard.py`,Docker 路径和胶囊共用,四条:
  - **单个镜像的大小**(配额 `image_size`,GiB,默认 20):按 manifest 里各层压缩后的大小算,超过就不拉。只有经镜像缓存拉的才知道大小,没配控制器时这一条不起作用。
  - **同时拉取的个数**(配额 `image_pulls`,默认 5):额度按项目设置,**每个节点在自己内存里分别计数**(用户 12-17 定)。超出的按先来后到排队,等 `[compute] image_pull_wait_timeout`(600 秒)还没轮到才失败。两项额度在节点上缓存 30 秒。
    - ⚠️ 不要改成所有节点合计:最初做的就是那样(6c0167ff,表 `image_pulls`),每次拉取都写库并抢项目那一行锁,几千个节点时扛不住;而且全项目共用 5 个名额,大项目一扩容就排队超时。
    - 用量接口里 `image_pulls` 的 `in_use` 因此固定为 0。
  - **拉取时保留空间**(`image_disk_reserve_percent`,默认 10):⚠️ manifest 只写压缩后的大小,解开后多大事先不知道,所以拉取期间每 0.5 秒看一次剩余空间,低于保留值就中断。CRI 取消 gRPC 调用,Docker 断开 `/images/create` 的连接。空间已经不够时,只允许"拉"节点上已有的镜像(重启的胶囊每次都会重新拉一遍)。
  - **磁盘用到 85% 立即清理**(`image_disk_high_percent`/`image_disk_low_percent`,85/80):5 秒看一次,没有容器用的镜像连续两次看到就删,删到 80% 为止;不等原来每小时一次、连续两轮的清理。刚拉完 10 分钟内的不删,它的容器可能还没建好。
  - 前两条在配额接口里(`/v1/quotas`、`/v1/quota_classes`),可以按项目单独调;后两条保护节点,只在配置里。
  - 租户看到的原因都以 `The image could not be pulled: ` 开头。`reasons.for_tenant` 原样放行 `ImagePullRefused` 的子类。
  - ⚠️ zun-compute 容器里必须能看到运行时报的镜像目录(Docker 的 `DockerRootDir`,CRI 的 `ImageFsInfo`),看不到就只写告警、不做空间保护。
  - ⚠️ eventlet 模式下 CRI 的拉取不能中断(gRPC 在另一个线程里),原生线程模式才行。
  - 2026-12-17 测试床实测(10 GB 小盘,单独的 containerd 和 dockerd 29.8.2):压缩后 89 MB、解开 20 GB 的镜像连拉 3 次,两种运行时都在解包中途停下,占的空间 1～1.5 秒内全部还回;磁盘 88% 时只删到 80% 以下为止;剩 5% 时节点上已有的镜像照样能拉,没有的立即拒绝。
  - ⚠️ XFS 给正在变大的文件预分配空间(单个文件最多几 GB),小盘上剩余空间会一步跌到保留值以下,所以保留值不能太小。
  - ⚠️ 只看 CRI 报的第一个镜像目录(默认 snapshotter)。devmapper 用自己的存储池,不在保护范围内。
  - **一并修了:** dockerd 开始回答之后才报的错(例如磁盘满)原来被 docker-py 忽略,接着建容器才报镜像不存在;现在直接作为拉取失败。
- **删容器时不再误删别的容器还要用的 Docker 网络(2026-12-17):** dockerd 的 `inspect_network` 的 `Containers` 只列运行中的容器。原来只看它,所以同一网络上停着的、或刚建好还没启动的容器不算数,网络被删,那个容器再也启动不了(`network … not found`)。测试床上紧接着删旧建新就碰到了。现在再用 `containers(all=True, filters={'network':…})` 查一次,并记住正在建容器的网络(dockerd 还不知道那个容器)。别的节点也在用同一网络时原来就不删,所以多节点时不容易碰到。
- **胶囊容器自己退出后立即发现(2026-12-16):** 原来靠 60 秒一次的巡检,而且第一轮只把退出写进库、第二轮才重启,测试床实测第一次重启要等约 2 分钟(kubelet 是马上),期间也没有 `back_off_until`。现在探针那个周期任务(默认 2 秒)每轮问一次 CRI 本节点所有已退出的容器(和 kubelet 的 relist 一样,一次调用),发现后记下退出、按退避重启。巡检仍在,作为兜底。
  - 巡检写状态时带 `if_unmoved`:它读记录之后别人已经处理过的,不再用旧状态覆盖。
  - 主容器都结束后,等待中的 sidecar 不再重启。
  - **一并修了:** ①容器重启后探针状态从头开始(原来沿用上一次运行的 `ready` 和 `startup_passed`,刚重启就算就绪、启动探针被跳过);②胶囊里一个容器停着时,其他容器的探针照常跑(原来胶囊是 `Stopped` 就全部跳过,有了退避会停到 5 分钟)。
- **CRI 路径支持 `--pids-limit`、`--shm-size`、`--ulimit`、`--tmpfs`、`--init`(2026-12-22,`ab519ee0`/`1307098f`):** CRI 没有这五项的字段,原来前一项报"本节点无法应用"、后四项直接拒绝。现在由一个 NRI 插件写进容器规格,代码在 `contrib/zun-nri`(Go,静态编译,随 Zun 镜像一起构建,在镜像里是 `/usr/local/libexec/zun/zun-nri`,配套的 init 是 `/usr/local/libexec/zun/zun-init`,即 tini-static)。
  - **做法:** 驱动把要求写成容器注解(`zun/container/cri/nri.py`),键是 `zun.openstack.org/nri.` 加 `pids-limit`(个数)、`shm-size`(字节)、`ulimits`(JSON 列表)、`tmpfs`(JSON,路径到选项)、`init`(`true`)。插件在 CreateContainer 时读注解:设 pids 上限;把 `/dev/shm` 换成指定大小的 tmpfs;加 rlimit;加 tmpfs 挂载;把宿主机上的 init 只读挂到 `/sbin/zun-init` 并放到命令最前面。没有这些注解的容器它不碰(胶囊成员没有这五项,所以不受影响)。
  - ⚠️ **containerd 不会等一个不在的插件。** 插件不在时注解没人读,容器照样建出来,只是没有限制。所以有两道检查:
    - 插件向 containerd 注册成功后,一直持有状态文件(`[DEFAULT] cri_nri_state_file`,默认 `/run/zun-nri/state`)的 flock 锁,文件里写它提供哪几项。驱动每次创建前看这把锁:没人持锁(插件没起、死了、文件是上次留下的)就按"本节点无法应用"拒绝,租户能看到是哪个参数。zun-compute 容器里必须能看到这个文件(挂了宿主机的 `/run` 就行)。
    - 插件把做了哪几项写进规格的注解 `zun.openstack.org/nri.applied`。容器建出来后、启动前,驱动从 CRI 的详细状态里读规格核对;对不上(检查通过之后插件才消失)就删掉这个容器并报错。这种情况租户只看到"容器无法创建",原因在节点日志里。
    - **连错运行时(2026-12-28 生产 worker4):** 同一台主机上 cri-o 和 containerd 默认都监听 `/var/run/nri/nri.sock`,后启动的把先启动的顶掉。cri-o 重启后插件连到了 cri-o:锁还在,驱动以为可用,容器却没人处理,全靠上一道核对拦下。两处改进:插件加 `-runtime containerd`,连到别的运行时就退出、不持锁;节点上给 containerd 单独的 `socket_path`(`/etc/containerd/conf.d` 加一个文件),插件的 `-socket` 跟着改。
    - containerd 自带的校验(`default_validator` 的 `required_plugins`)也能做到"插件不在就拒绝",但默认关着,开它要改各节点共用的 containerd 配置,所以没有依赖它。
  - **init 只在插件启动时带了 `-init <宿主机路径>` 且文件存在才提供**,否则 `--init` 照旧拒绝。文件必须在宿主机上:运行时是从宿主机把它挂进容器的。
  - **tmpfs 的选项插件只认一个名单**(ro/rw、exec、suid、dev、各种 atime、sync,以及 size、mode、uid、gid、nr_inodes、nr_blocks),没说的按 docker 的默认补上 `noexec,nosuid,nodev`。`/dev/shm` 不能当 tmpfs 路径写,要用 `--shm-size`。
  - **`--shm-size` 不能超过内存上限**(两种驱动都查,在 `compute/manager.py`,租户能看到原因):写进 `/dev/shm` 的内容算容器自己的内存(实测,Kata 里和宿主机上都是),超过上限的大小永远写不满,写到一半容器就被杀。没有内存上限时不查。`--shm-size` 也不能和挂在 `/dev/shm` 的卷同时要(CRI 驱动拒绝)。
  - **有的运行时拿到限制却不执行。** 新增两个列表选项 `runtimes_dropping_pids_limit`、`runtimes_dropping_shm_size`(默认空):容器的运行时在列表里时,两种驱动都拒绝对应的参数。上游 Kata(到 4.4.0)会把 pids 上限从规格里去掉,`/dev/shm` 固定 64 MB,用这样的 Kata 时要把 `kata-*` 写进去;fork 的 `fivetime-4.4.0-7cdc4b6` 起两项都执行,不用写。⚠️ Docker 驱动原来把这两项原样交给 Kata,被悄悄丢掉,没有任何提示。运维设的默认 pids 上限(`[docker] default_pids_limit`)不是容器要的,不在拒绝范围内。
  - 2026-12-22 测试床实测(node-04,CRI 驱动,Kata 7cdc4b6,经 DaaS 网关用 docker 客户端):
    - `--pids-limit 40`:容器内 `pids.max` 是 40,到 40 个进程后 fork 报 `Resource temporarily unavailable`。
    - `--shm-size 128m -m 256m`:`/dev/shm` 128 MB,写满 128 MB 后 `memory.stat` 的 shmem 是 134217728。
    - `--ulimit nofile=1234:2345`、`--tmpfs /scratch:size=32m`、`--init`:软硬上限、挂载和 1 号进程(`/sbin/zun-init -- sleep 600`)都对;五项一起用也都对,`docker inspect` 里五项都能读回。
    - 停止再启动后五项都还在(启动时容器是重建的,注解跟着走)。
    - 停掉插件后要 `--pids-limit`:三次都被拒绝,提示 `This host cannot apply --pids-limit`;插件留下的旧状态文件没有被当成"插件在"。
    - 插件不在、但有别的进程持着锁(模拟检查之后插件消失):容器被删,节点上没有留下容器和沙箱。
    - tmpfs 写了名单外的选项(`context=`):插件拒绝,没有留下沙箱。
  - ⚠️ 没测:runc/gVisor 下的这五项;Kata 的 `shared_fs` 不是 virtio-fs 时 init 文件能不能挂进虚拟机;带端口映射、带卷的容器同时用这五项。
- **docker 驱动"不存在"按状态码判断(2026-12-24,`81ebf2d3`):** `is_not_found()` 原来是 `'404' in str(e)`。docker 报错的文本带着请求的 URL,也就带着容器 ID;ID 里有 `404` 三个数字的容器(约六十五个里一个),dockerd 的任何报错都被当成"容器不在了",删除失败会被当成删除成功,记录删了、容器留在节点上。现在有状态码只看是不是 404,没有状态码的才看文本里有没有 `404 Client Error`。上游是同样的代码,已提交 <https://review.opendev.org/c/openstack/zun/+/1022063>;上游合并后这里不用再改。⚠️ 只有单测,没有用 ID 含 404 的真实容器验证。
- **启动时拉取被拒不记成错误(2026-12-24,`16b99f82`):** `disk_holds_image` 开着时,CRI 路径上停止的容器再启动会重新拉镜像,标签换成更大的镜像会被拒。`container_start` 把 `ImagePullRefused` 接住:动作仍以 Error 结束,容器保持 Stopped,原因在 `status_reason`,节点日志只有一行 INFO。测试床 node-04 实测过。
- **NRI 插件的部署(2026-12-24):** fork 的 chart `openstack-helm` `2e896b0e5` 加了 `container_runtime.cri.nri.enabled`(默认关),打开后 `zun-nri` 作为 `zun-compute` Pod 的第二个容器运行,并把 `zun-init` 放到宿主机 `/opt/zun/libexec`。⚠️ 跑 Zun 的节点不要打开 containerd fork 的 `rootfs_limit_annotation_prefix`:驱动已经自己从磁盘里减过镜像大小,打开后会被 containerd 覆盖。
- **`--rm` 容器的记录留够时间给人读(2026-12-24,`cae55d32`):** 运行时自己移除的容器记录标为 `DELETED`,`delete_unused_containers` 每分钟删一次。等退出码的一方(DaaS 网关每 2 秒读一次)靠这条记录取结果;任务恰好在容器结束后一两秒内轮到时,记录没读到就没了,`docker run --rm` 的失败命令返回 0(生产 94 次里 4 次)。现在最近 20 秒内写过的记录留到下一轮(`Manager._REMOVED_KEPT_FOR`),卷照旧在标记时归还。测试 `test_a_removed_container_is_kept_to_be_read.py`。
- **只创建、没运行过的容器不记退出码(2026-12-24,`bd5cabf4`):** dockerd 对刚创建的容器报 `Running=false`、`ExitCode=0`。docker 驱动原来只看"不在运行"就把这个 0 当成结果记下;带自动删除的容器若在运行前后被读到一次,`DELETED` 记录上就留着一个不是 `None` 的 0,等退出码的一方(DaaS 网关)看到就直接返回,`docker run --rm` 的失败命令返回 0(生产 156 次里 1 次,上一条的 20 秒保留并不能挡住它)。现在 `_has_returned(state)` 对 `Status == 'created'` 返回假,`_record_exit_code` 和 `_populate_container_state` 都用它。测试 `test_a_container_that_never_ran_returned_nothing.py`。
- **胶囊的列表和详情带 `status_detail`(2026-12-24,`1332873d`):** 任务结束、虚拟机和卷已释放的胶囊在 `status_detail` 里标 `released`(`consts.CAPSULE_RELEASED`),但胶囊视图的 `_basic_keys` 没有这个字段,调用方(kubezun)分不出"已释放"和"只是停了",只能按一小时回收。现在视图带上它。测试 `test_a_released_capsule_says_so.py`。两条随镜像 `e097a006` 于 2026-12-25 00:27 UTC 上到 tk-001-002(rev 192)。
- **挡住建网络的那一行要跨项目找(2026-12-25):** `62a9ab06` 把 `_create_network_attempt` 里查 ZunNetwork 行改成了管理员上下文,但 `get_admin_context()` 默认不带 `all_projects`,`_add_project_filters` 对没有项目的上下文按 `user_id IS NULL` 过滤,一行也找不到,那次修复等于没生效(当时的测试 mock 了 `ZunNetwork.list`,没走到过滤)。现在带 `all_projects=True`。测试 `test_the_blocking_row_is_found_across_projects.py` 走真实数据库层。qinling-dev 发现。未上生产。

### 2026-12-25 跟随输出的流:先连上 dockerd,再答复客户端

- **现象**(生产,Docker 驱动 + Kata):`docker run --rm image echo x` / `podman run --rm` 约每 50 次有 1 次什么都不打印,退出码正确;不带 `--rm` 时 `docker logs` 里有那一行。
- **根因**:dockerd 的 `ContainerAttach` 要先取容器状态锁才把输出管道挂上,而 `start` 在整个启动期间(Kata 起虚拟机约 8 秒)持有这把锁。客户端是"attach 得到答复后再 start";但 wsproxy 是先答复客户端的握手、之后才去连 dockerd,于是到 dockerd 的连接在 start 进行中才到,被挡到启动结束,和容器写出第一行同时发生。容器先写,那一行就只进日志、不进这条流(`logs=0`,不补发)。抓包证据:丢失的连接 dockerd 只发了 101 和关闭帧,101 在连接结束前约 0.36 秒才发出。
- **改动**:`zun/websocket/websocketproxy.py` 新增 `_follow()`;签名令牌模式下(`token_verify_key` 已配置)日志流在 `validate_connection` 里——也就是答复客户端握手之前——就连上 dockerd,`_new_logs_client` 直接用这条连接。连不上时客户端得到的是 HTTP 错误,不是升级后断开。读日志文件的路径(CRI)不受影响,文件里什么时候打开都是全的。
- **两种令牌模式都覆盖**(`a1d8f080` 之后的提交):未配置 `token_verify_key` 时,日志流也在升级前查容器、核对令牌并连上 dockerd;令牌不对或容器不存在时不连,仍在升级后拒绝。连 dockerd 最多等 45 秒(`FOLLOW_DIAL_SECONDS`),要长于一次启动。
- **没覆盖的**:交互式 attach(`ATTACH_FLAG`)没有动。
- **配套**:DaaS 网关要同时改成"先连通后端流,再给 docker 客户端回 101",否则网关自己先答复,这里的顺序保证传不到客户端。
- 测试:`zun/tests/unit/websocket/test_followed_before_it_is_answered.py`(5 个,3 个在旧代码上失败)。


### 2026-12-25 同一瞬间到达的请求不必都选同一台;没有终端的容器 resize 不再报错

- **调度:在最优的几台里随机选(照 Nova 的两个选项)。** 调度器先选节点、后在 Placement 里占资源,同一瞬间到达的请求读到同一份数字,都选当时最空的那台;占资源失败才换下一台,而节点有余量时都能占成功。生产实测(12-25,portainer-test 报、qinling-dev 在节点核对):三批同时创建的 4 个容器每批整批落在一台,隔 7–9 秒逐个创建的 4 个分在两台。新增 `[scheduler] host_subset_size`(默认 1)和 `[scheduler] shuffle_best_same_weighed_hosts`(默认 False),名字、含义、默认值都照 Nova 的 `[filter_scheduler]` 同名选项(`nova/scheduler/manager.py` 的 `_get_sorted_hosts`):前者从权重最高的 N 台里随机取一台放到最前,其余顺序不变;后者只把权重完全并列第一的几台打乱。默认值下行为与原来完全相同。
  - 与 Nova 不同的一点:随机只在"属主反亲和权重与第一名相同"的节点之间进行。空闲内存权重只在 [0,1] 内给反亲和排名相同的节点分先后(`breaks_ties_only`),已经带着同属主胶囊的节点不会被随机选到没有的节点前面。
  - 规格相同的节点空闲时权重并列或接近,`host_subset_size` 保持 1 不会有改善;要起作用,部署时把它设成大于 1,或打开并列打乱。这只降低扎堆的概率,不保证副本分开;保证分开要反亲和(Nova 是服务器组过滤器加计算节点上的后置检查),fork 里没有,未做。
- **没有终端的容器 resize 直接成功。** 客户端(Portainer)对它 attach 的任何容器都调 resize,不管有没有终端。runc 对没有终端的任务什么都不做并返回成功;Kata 返回 "resize pty … no tty",于是每次 attach 是客户端的一个 500 和节点上约 80 行 ERROR(manager 一条加 oslo.messaging 的整段堆栈),租户可以反复触发。现在 `container_resize` 对 `tty is False` 的容器直接返回,运行中和未启动的都一样;`tty` 为空(字段出现之前的旧记录)照旧交给运行时。

### 2026-12-25 标准输出和标准错误分开(API 1.78)

- **现象**:经 DaaS 网关 `docker run`(不带 `-t`)和 `docker logs`,容器写到标准错误的内容全部出现在客户端的标准输出里,`2>/dev/null` 不起作用、`> out.txt` 会混进警告。exec 没有这个问题。
- **原因**:两个运行时都知道每段输出属于哪一路(dockerd 给每段加帧头,CRI 日志文件每行写着 stdout/stderr),是在路上丢掉的——跟随输出用的 dockerd websocket 不带标记(moby `container_routes.go` 的 `MuxStreams: false`),历史日志经 docker-py 的 `logs()` 拼成一段文本。带标记的流式 attach(1.67/1.70)早就有,但只对带 `-i` 的容器开放,最普通的 `docker run 镜像 命令` 用不上。
- **改动**:
  - `GET /containers/{id}/attach?stream=true` 在 1.78 起对没有 `-i` 的容器也回答;令牌里 `stdin` 取容器的 `interactive`,客户端发来的输入不会到容器(`ExecStream` 本来就按这个字段丢弃)。不带 `stream` 的旧 attach 仍然拒绝。
  - `GET /containers/{id}/logs?apart=true`(1.78)回答 `[[stream, text], ...]`,按写入顺序,相邻同一路的合并。Docker 驱动直接读 dockerd 的帧(`docker/utils.py` `logs_apart`),CRI 驱动用日志文件里的标记;共用 `zun/container/pieces.py`。新 RPC `container_logs_apart`(1.5)。
  - **不带 `apart` 时任何版本的回答都和以前逐字节相同**(有单测锁住);胶囊的日志接口没有动,kubezun 不受影响。
- **没改**:wsproxy、跟随日志的会话(`logs?follow=true`,仍是合并的一路,留给带终端的容器和旧客户端)。
- **滚动期间**:新 zun-api 遇到旧 zun-compute 时 `apart=true` 会因为对端没有这个 RPC 方法而失败,网关按"不支持"退回合并的读法。

### 2026-12-25 创建途中被删除:409 而不是 500

- 现象(kubezun-dev 测试床实测):带 PVC 的胶囊创建后 1–8 秒删除,16 个里 7 个的 DELETE 先返回 500 共 54 次(最长约 7 秒),随后成功;compute 每个这样的胶囊打出几百行带堆栈的 ERROR。没有残留卷挂载。
- 原因:记录上的 host 是 compute 申请资源时才写的,在那之前它先等卷、挂卷,并把 volume_mapping 写在这条记录名下。host 为空时 API 的 DELETE 直接删记录,被外键(1451)挡住,直到 compute 发现记录已标记删除、把挂上的卷卸掉为止。
- 改动:API 这一分支(`drop_unplaced`,普通容器和胶囊共用)遇到外键拒绝时回 409 "is being created on a node … try again shortly",带 force 也一样,不存在的仍是 404。compute 的 `do_container_create` 在记录已不存在(ContainerNotFound / ContainerActionNotFound / DBReferenceError)或胶囊被放弃(CapsuleCreateAbandoned)时只记一行 INFO。
- 没有做的(评估过,用户 12-25 定只做 409):让 API 在调度时就写 host。测试床原型证实它能消掉 500,但 compute 启动时会把排队中的普通容器创建判为失败,周期核算会把未申请资源的容器算两遍,胶囊从删除到消失变成 24–36 秒,节点宕机时删不掉,共六处要改。

### 2026-12-26 zun-stream-gate:节点代理不用 root 也能 attach 和跟随日志

**起因**:生产把 zun-worker4 的普通容器灰度到 CRI 驱动,落在上面的容器 `logs -f`、attach、前台 `docker run` 全部没有输出,当天回退。CRI 容器的这两类会话由节点上的 zun-wsproxy 直接向 containerd 查状态、要 attach 的流、读 `cri_log_root` 下的日志文件;生产的 zun-wsproxy 是加固过的 Pod(专用账号、去掉全部 capability、根文件系统只读、不挂宿主机目录),containerd 的套接字是 root 660,所以每次都被拒。测试床的代理一直以 root 运行,测不出来。带终端会话的窗口大小(`.sizes` 目录)也在日志目录下,同样读不到。

**不给代理 root**:它是租户字节直接到达的进程。改成由 zun-compute 旁边的一个小服务代办:

- `zun-stream-gate`(`zun/websocket/gate.py`,入口 `zun.cmd.stream_gate:main`):root,只开一个 unix 套接字,不监听网络端口,不 fork、不执行命令、不调运行时的 exec。只做四件事,每件只针对凭据里写明的那个容器:`look`(运行时说它是什么状态)、`join`(向运行时要一个 attach 的流地址,一次性,由代理自己去连,所以实时流不经过它)、`read`(日志新增的内容,每次最多 256 KiB)、`size`(留给终端的窗口大小)。请求里除了这四个词什么都不读:日志路径由它用凭据里的 uuid 自己算,运行时的容器 id 由它自己查库。
- **凭据**(`zun/websocket/gate_permit.py`):会话令牌是代理拆的,代理手里有那把密钥,被攻破就能自己造令牌,所以代办进程不能信令牌。zun-compute 另用一把本节点的密钥封一份凭据放进会话里,代理只转交、拆不开也造不出。密钥是 `[websocket_proxy] gate_key_file` 指的文件,compute 和 gate 谁先启动谁创建(`O_EXCL`,0600),两者共用一个目录,代理看不到。跟随日志的会话存在 `logs_url`(255 字符的列)里,放不下封好的凭据,用短签名(`mark_log`:过期时间+HMAC,绑定 uuid、起点、哪一路)。
- **代理侧**(`zun/websocket/node.py`):`Direct`(原来的做法,代理自己动手)和 `ThroughGate` 两种,会话代码(`CriAttachStream`、`_follow_log_file`、终端大小)只认这一层。`[websocket_proxy] gate_socket` 没配就是 `Direct`,行为和以前一样。
- 配置:`gate_socket`(套接字路径,代理和 gate 都读)、`gate_socket_group`(套接字给哪个组,即代理的组,模式 0660)、`gate_key_file`(compute 和 gate 读)。
- gate 不可用时:attach 被拒 502 `the container runtime could not be reached on its node`;跟随日志以 1011 关闭并说明,不再像安静的容器那样一直等。

**测试床实测**(node-04,镜像 `93d7ef35` 加本改动;代理按生产的形式跑:UID 42490、capability 全空、no-new-privs、根只读、只挂配置和套接字目录):attach 两路各 6 行/6 秒;前台 `docker run` 4/4 退出码 7、两路分开;`run -i` 管道输入 2/2;`run -it` 和 `exec -it` 的窗口大小 33×111、44×122 都对;`start -a`、`logs -f` 两路都有输出。停掉 gate:attach 被拒(代理日志 40 次 `zun-stream-gate could not be reached`),恢复后正常。

**没有做的**:chart 还没改(compute 的 Pod 加容器、两个 Pod 共用套接字目录);`Follower` 的读上限只在 gate 里用,`Direct` 仍一次读完;gate 的并发和 `logs -f` 压测没做。网关在流被拒时客户端的表现(attach 打印了原因但不结束,`logs -f` 静默返回)是网关一侧的事,另修。

### 2026-12-26 CRI 节点:attach 到已在运行的终端容器,终端大小不生效

**生产灰度发现**(openstack-test,zun-worker4,rev 204):`run -dt` 的容器,之后 `docker attach` 或经接口调整终端大小,HTTP 200 但容器主进程的终端始终是 0 行 0 列(`stty size` 读不到),vi、top 这类全屏程序画不对。`exec -it` 正常;`run -it`(启动前先 attach)也正常。Docker 驱动的节点正常。

**根因**:attach 有两条会话。启动前 attach 走流式会话,带封好的许可,代理经 zun-stream-gate 读大小。attach 到已在运行的终端走的是老会话——地址存在 `container.websocket_url`(255 字符的列)里,代理直接读 `cri_log_root/.sizes` 下的文件。代理 Pod 是非 root、也没有挂这个目录(这正是上 zun-stream-gate 的原因),读不到就当作"没人设过大小",不报错。测试床以前代理以 root 跑在宿主机上,所以没暴露。

**修复**:和跟随日志一样用短标记。`gate_permit.mark_size(uuid)`(独立的 HMAC 子密钥,只在令牌有效期内有效)由 zun-compute 在 `get_websocket_url` 里附在地址后面(`#size=<标记>`,仅终端容器、仅配置了代办密钥时);代理 `size_mark_of()` 拆出标记、拨号用不带标记的地址,`Unframed` 拿标记向代办开一个只能做 `size` 的会话。代办 `open_size` 校验后只允许读这一个容器的大小,不能 look/join/read。没有代办的部署行为不变(仍直接读文件)。

**测试床**(node-04,代理非 root):从 33x111 的伪终端 attach 到运行中的 shell → `stty size` 得 `33 111`,`/dev/console` 同;接口调成 44x122 → `44 122`;窗口变 20x70 → `20 70`;`run -it` 仍是 `33 111`。修复前同样步骤始终读不到大小。

⚠滚动期间新 compute 配旧代理时,旧代理会把带 `#size=` 的地址原样拿去拨号;compute 和代理要一起换。

### 2026-12-26 CRI 驱动:`podman cp` 传入(copyUIDGID)不再被拒

**生产灰度发现**(openstack-test,zun-worker4,rev 204):`podman cp 本机文件 容器:路径` 在 CRI 容器上必定 400,客户端只显示 "400 Bad Request";`docker cp` 双向和 `podman cp` 传出正常。podman 每次拷入都带 copyUIDGID(它的 `-a` 默认开),docker 只有 `cp -a` 才带;CRI 驱动的 `put_archive` 见到这个选项就拒("cannot chown the files to the container's user")。

**修复**:选项的意思是"文件归容器的用户"。解包的 tar 本来就以容器的用户在容器里执行,加 `-o`(不保留归档里写的属主)就是这个语义,GNU tar 和 busybox tar 都认。不带选项时照旧保留归档里的属主。

**测试床**(node-04,归档里文件属主 1234:1234):root 容器带选项 → 0:0,不带 → 1234:1234;`--user 1000:1000` 的容器带选项 → 1000:1000;内容正确,HTTP 200。

### 2026-12-26 zun-stream-gate:容器记录不再每次 look 都读

**压测发现**(测试床 node-04,代办以 root 只留 CHOWN 一个 capability 运行):12 个容器、36 路 `logs -f` 加 12 路 attach 共 48 个会话,代办就占满一个核(66 秒用了 76.9 秒 CPU);单独 36 路 `logs -f` 占 66.7%,12 路 attach 占 19.6%。`perf trace` 5 秒内 30 万次 futex、7 万次 ioctl:每个会话每 0.3 秒 look 一次,每次都从数据库读一遍容器记录(只为了拿运行时里的容器 id),48 个会话就是每秒约 160 次查询。代办是单进程 Python,一个核就是它的上限。这笔开销以前也有,分散在代理为每个连接 fork 出的子进程里,各自连数据库。

**修复**:`_Session._seen`。记录只为取运行时的容器 id,而这个 id 在容器运行期间不变:看到它在运行就记住,之后的 look 只问运行时;运行时不再说它在运行(结束、被重建、运行时不认识这个 id)才重新读记录,重新启动后换了 id 的容器在这时被找到。`join` 一个会话只有一次,仍按当前记录。

**修复后**(同样的负载):36 路 `logs -f` 13.8%,12 路 attach 5.4%;102 个会话(90 路 `logs -f` + 12 路 attach,另有 6 路被网关的每租户限速挡下,与代办无关)24.5% 一个核、常驻内存 169 MiB、121 个线程,代办和代理 ERROR 0,所有流行号连续无缺。空闲时 145–167 MiB、19 个线程、CPU 0。按这个比例,一个节点约 400 路同时跟随的日志会用满代办的一个核。

### 2026-12-26 CRI 驱动的读数:内存上限、进程数、进程列表

生产灰度时 portainer-test 报的三处(只在 CRI 容器上):

- **内存上限为空**:运行时的统计里没有上限,`sample_counters` 一直填 `None`,客户端有用量没有分母。改为用容器创建时的 `memory`(MiB)换算成字节;没设或不是数字仍是 `None`。
- **进程数为空**:CRI 的容器统计没有 pids,沙箱统计有 `process_count`。容器独占一个沙箱(普通容器都是)时,沙箱的数就是它的;一个沙箱里有多个容器(胶囊)时不给,不把共用的数算到谁头上。`_sandbox_networks` 拆成 `_sandbox_figures`,一次调用同时给网络和进程数。
- **进程列表多一行 `ps None`**:客户端不带参数时,`ps_args` 经查询串到驱动是字符串 `'None'`,被当成参数执行了 `ps None`。`None`、空串、`'None'` 都按 `ps -ef`。

**不改的**:收发包数。CRI 的网络统计只有字节和错误数,没有包数,仍为空。CPU 的宿主机时间计数也仍为空(虚拟机里的容器没有),由网关在 docker 形状的文档里用读数时间代替(openstack-daas `8f07ef2`)。

**测试床**(node-04,`docker stats` 真客户端):3 个跑满一核、限 256 MiB 的容器,CPU 99.5%–100.2%,内存 4.6–4.8 MiB / 256 MiB,PIDS 1;`docker top` 两行(sh 和 `ps -ef`),`docker top -o pid,comm` 按参数执行。

### 2026-12-26 `--rm` 容器被运行时删掉后,端口立即释放

**现象**(生产,openstack-test):`docker run --rm` / `podman run --rm` 的容器自己退出后,它的地址还在服务名下多留 42–66 秒,解析轮到这个已经不在的地址就超时。

**原因**:这类容器由运行时自己删(Docker 驱动)或由驱动标记(CRI 驱动 `remove_the_ended`),记录只标成 DELETED,留给等退出码的客户端读;记录和 Neutron 端口要等周期任务 `delete_unused_containers`(每 60 秒一轮,且最后写入后先留 `_REMOVED_KEPT_FOR` = 20 秒)才删。端口在,它的地址就在名字下——Neutron 现在一个名字保存所有同名端口的地址(同名端口 DNS 记录的修复),所以多出来的是一个死地址。卷早就改成当场释放了(`release_volumes_of_removed`),端口没有。

**改法**:`release_volumes_of_removed` 放完卷后调 `_release_ports_of_removed`,按 `container.addresses` 当场 `delete_or_unbind_ports`(`preserve_on_delete` 的只解绑)。两种驱动走同一处。记录照旧保留。放不掉只记日志,留给后面的删除。

**副作用**:后面的删除会再放一次端口,发现已经没有,打一条 WARNING(`delete_or_unbind_ports` 里那句关于 libnetwork 的旧话),每个 `--rm` 容器一条,不影响结果。CRI 驱动下端口先于沙箱删除,沙箱到删除时照常清理(CNI 的删除只用本机登记,不查 Neutron)。

**测试床**(node-04 CRI、node-06 Docker,同别名 4 个 `--rm` 容器自己退出):改前地址在容器从列表消失后 27–85 秒才撤掉,改后 0–1 秒(3 个 CRI、1 个 Docker)。6 个并发 `run --rm` 的输出和退出码(11–16)都对;100 秒后没有残留记录、端口和沙箱,compute 日志无 Traceback。

**补一条漏掉的路径(同日,生产 rev 206 复测发现)**:放卷和放端口由"把容器标成 DELETED 的那一方"触发。查看(show)和状态同步会触发;dockerd 事件监听(`runtime_watch`)标了却不触发,状态同步又跳过已标记的。有客户端在等的 `run --rm`(docker 命令行即使带 `-d` 也会发 wait,网关因此一直在查看)2–11 秒就放;Portainer 的"自动删除"容器没人查看,Docker 驱动节点上仍残留 25–83 秒(CRI 驱动走 `remove_the_ended`,不受影响)。这个缺口对卷也一直存在。

改法:`RuntimeWatch` 加回调 `removed`(manager 传 `release_volumes_of_removed`),看到 auto_remove 的容器是 DELETED 就调——事件到时已被标记、或这次查看才标记,两种都调;释放本身按 uuid 只做一次。另外多订阅 dockerd 的 `destroy`:运行时在 `die` 之后片刻才删,`die` 时去看可能还在(记成 Stopped),等 `destroy` 再看一次。`destroy` 只对 auto_remove 的容器处理:别的容器是被某个操作删的(操作自己收尾),或被人背着删的(留给状态同步去修)。

**测试床**(按 Portainer 的方式,create + start 直接走 API、不发 wait;同别名 8 个自动删除容器):改前 Docker 驱动的 3 个比 CRI 的晚 20 秒撤地址,改后 0–4 秒。回归:普通容器 stop/start/restart/rm、带退出码的 `run --rm`、自己退出的非自动删除容器保持 exited 可删,都正常;两台 compute 日志无 Traceback。

### 2026-12-27 胶囊的 hostAliases 和 dnsConfig.options(API 1.79)

**现象**(测试床,kubezun):Pod 的 `hostAliases` 没进 `/etc/hosts`,DNS 选项没进 `/etc/resolv.conf`,都没有报错。驱动和数据库列早就有(1.53 给普通容器加的 `extra_hosts`、`dns_options`),只差胶囊模板没读。

**改法**(只改 zun-api,无迁移,无对象版本变化):
- `spec.hostAliases: [{"ip", "hostnames": [...]}]` 展开成 `extra_hosts` 的"名字:地址"。`k8s` 没有上限,这里最多 1024 个名字、JSON 后 60000 字节(列是 TEXT,64 KiB)。IP 和名字在 API 就校验:节点把它们写进 hosts 文件,到那时才报错就是一个已接受却起不来的胶囊。带 `%zone` 的 IPv6 拒绝(Python 接受任意文本的 zone,包括换行)。
- `spec.dnsConfig: {"options": [{"name", "value"}]}` 成为 `dns_options` 的 `ndots:5`、`edns0`,最多 32 项。`dnsConfig` 的其他键(`nameservers`、`searches`)拒绝:resolver 和搜索域仍由两个 annotation 给,静默忽略会让人以为生效了。
- 低于 1.79 带这两个键就拒绝(以前静默忽略)。

### 2026-12-27 `get_archive` 有上限,并能只问路径上是什么(API 1.80)

**现象**(生产,openstack-test 和 portainer-test):`docker cp` 拷出约 12 MB 以上必定失败,多数等满 60 秒 RPC 超时。`podman cp` 拷入 300 MB 失败,实际失败的是拷入前查看目标目录的请求。

**原因**:
- 整个归档放进一条 RPC 回复,base64 后超过 RabbitMQ 的 `max_message_size`(16 MiB),回复发不出去,调用方只能等超时。CRI 节点还有一处:containerd 的 ExecSync 回复同样最多 16 MiB,报 `RESOURCE_EXHAUSTED`,到 API 是 500。
- Docker 驱动先把整个归档读进 zun-compute 的内存再发。zun-compute 没有内存上限,**租户拷一个大目录就能耗尽宿主机内存**。
- 客户端每次拷贝前的 HEAD 也走同一条路,为了看一个目录的属性把里面的文件全读一遍。

**改法**:
- `[compute] archive_max_mb`(默认也是最大 11):边读边数,超过就停止并关闭对 dockerd 的读取,回 413(`ArchiveTooLarge`)。更大的由调用方用流式 exec 在容器里跑 tar。所有 API 版本都生效。
- 1.80 `stat_only=true`:只回 `stat`,不读内容。
- CRI 驱动的 `stat` 改成 docker 的写法(文件类型用 Go 的位,时间用 RFC3339),原来是裸的 st_mode 和秒数。
- 创建时某个字段超过数据库列(例如环境变量 64 KiB)回 400 并写明是哪个字段,原来是 500。

无数据库迁移、无对象版本变化。API 要在 compute 之后或同时换:新 API 把 `stat_only` 发给旧 compute 会失败,只影响滚动那几分钟里的 `docker cp`。

**测试床**(node-04 CRI、node-06 Docker,配合网关):1–60 MB 文件、104 MB 目录拷出校验一致;1.2 GB 目录 88 秒,大小正确,zun-compute 内存只涨约 12 MB。

### 2026-12-28 CRI 驱动:已删除的 `--rm` 容器不再变回 Stopped;找不到程序是 127

- **`--rm` 重名**(生产,worker4):容器结束后记录已标成 `Deleted`,但运行时里那个已停止的容器还在。随后任何一次 show 都去问运行时,又把记录写回 `Stopped`,约 2 秒后才由结束检查再标一次。这段时间名字被占住,`docker run --rm --name x` 连跑会报重名。现在 `auto_remove` 且已是 `Deleted` 的容器,show 直接按记录回答。
- **程序不存在**:CRI 把它当成运行时错误返回,`execute` 和 `docker cp`(靠容器里的 tar)因此回 500。现在 `execute` 与 docker 一样给退出码 127;拷贝回 400,写明缺哪个程序。识别两种说法:runc / Kata Go 代理的 `executable file not found`,和 runtime-rs 代理的 `the file X was not found`。

### 2026-12-28 主机不在线时 DELETE 容器回 409;列表的 next 保留条件

- **DELETE 容器**:所在主机不在线(心跳超时或 `forced_down`)时,原来是 500,现在是 409,文字不变,记录保留。调用方(Senlin 的伸缩组)据此稍后再删。只改了这一处:其它操作仍是 500,因为 kubezun 把 409 当作"这个请求本身不行",不会重试。
- **列表的 `next`**:原来只带 `limit`、`marker` 和排序,第二页会混进不符合条件的容器,或漏掉其它项目的。现在容器和镜像仓库列表保留过滤条件和 `all_projects`(容器还有 `size`),胶囊列表保留 `all_projects`,值都做 URL 编码。
- 主机失联后的重建由 Senlin 负责:先建新容器,主机恢复后再删旧的。Zun 不做本地删除(用户 2026-12-28 定)。

### 2026-12-28 容器和胶囊的 `host_status`(API 1.81)

- 租户能看到所在节点的状态,但看不到节点名。取值与 Nova 的 `host_status` 相同:`UP`、`MAINTENANCE`(在线但不接新任务)、`UNKNOWN`(没有心跳,不知道死活)、`DOWN`(已确认断电),空字符串是还没分到节点。
- 与 Nova 有三处不同:
  - `DOWN` 不只看 `forced_down`。服务记录新增 `fenced_at`:设 `forced_down` 时记下时间,该节点的任何一次心跳或清 `forced_down` 时清空;`GET /v1/services` 的 `fenced` 就是它非空。**满 `[DEFAULT]host_down_after`(默认 120 秒,最小 70)才是 `DOWN`,之前是 `UNKNOWN`**:误标的活主机 60 秒左右就会来心跳,`DOWN` 不会出现。重复设 `forced_down` 不重新计时;时间的写入和比较都用数据库时钟。节点回来后 `DOWN` 立即失效,变成 `UNKNOWN`,清掉 `forced_down` 才回到 `UP`。两处写入都在同一行的行锁内。
  - 节点被禁用又没有心跳时是 `UNKNOWN`;Nova 显示 `MAINTENANCE`,看不出节点已失联。
  - 默认租户可读(策略 `container:get_one:host_status`、`capsule:get:host_status`),Nova 默认只给管理员。
- 列表每页只查一次服务表(按节点名去重);策略不许看时不查。胶囊的成员容器没有这个字段。
- 需要迁移 `d2f6a9c4e8b1`。zun-compute 全部升级前,旧版的心跳不会结束 `DOWN`。
- 只读:删除和调度的行为都没有变。

### 2026-12-30 列表只取几列(1.82 `fields`):给"列出全部来对账"的调用方

`GET /v1/containers` 和 `GET /v1/capsules` 加 `fields=`(可选 uuid、name、host、status、task_state、project_id、user_id、created_at、updated_at;uuid 总在)。带了它,每条只返回这几项,数据库也只读这几列:一页一次查询,不建对象,不查胶囊里的容器,不查主机状态。翻页、排序、all_projects、按列过滤照旧;与 `labels`、`size` 一起用返回 400;1.82 以下的调用方行为不变。

为什么:对账(Ceilometer 每小时一次)要列出全部容器和胶囊只为知道"还在不在"。完整列表每条都是整行加展开,胶囊每个还要再查两次它的容器。本机实测一页 1000 条(sqlite,只看相对量):胶囊完整 2002 次查询、4.9 MB、11.2 秒;带 fields 1 次查询、90 KB、0.016 秒。容器完整 2 次查询、1.9 MB、2.4 秒;带 fields 1 次、90 KB、0.024 秒。

## 2026-12-29 节点上的计量记录(推拉分离);胶囊列表的 all_projects 要过策略

- **为什么**:定时采样原来是 Ceilometer → Zun API → zun-compute,事件也由 zun-compute 发,所以 zun-compute 一停,那台节点的推和拉同时停。Nova 的做法是 nova-compute 把实例的归属和规格写进 hypervisor 的域定义,节点上的 ceilometer-compute 只读本机(`instance_discovery_method=libvirt_metadata`)。这里照做。
- **做法**:`[metering] record_dir`(默认空=不写)。部署里设成主机 `/run` 下的目录(重启即清空:重启后文件是重启前的,对象可能已被搬走,要等核对后才可信)。设了以后 zun-compute 给本机每个容器和胶囊写一个 `<uuid>.json`,内容与 `GET /v1/hosts/{host}/stats` 的条目逐字段相同(同一个 `Manager._describe`),没有读数,另加 `schema`、`recorded_at`(内容上次变化的时间,没变不重写)。`_node.json` 记本机名、最近一次与数据库核对完成的时间和周期。目录 0755、文件 0644;写临时文件、fsync、再 rename。
- **什么时候写**:本进程里对象的每次保存之后(对象层的 `watch`),数据库删行之前删文件(顺序:释放分配 → 删文件 → 删行 → `delete.end`);每 `record_interval`(默认 60 秒)按数据库补齐和清理,数据库读不全就什么都不删。核对开始后被删的对象不会被写回。胶囊的子容器没有自己的文件,但它保存时重写胶囊的(胶囊是否占用取决于子容器是否启动过)。
- **不写什么**:环境变量、命令、密钥;标签只有 `metering.*`。目录不能挂进租户容器。
- **停机时为什么仍然对**:按"占着分配就计"计费,分配的变化都经过本机 zun-compute,它停着时不会变。
- **胶囊列表**:`GET /v1/capsules?all_projects=1` 以前没有校验 `capsule:get_all_all_projects`,现在不允许的回 403(对账要靠它区分"没权限"和"没有")。
- 采集器在 Ceilometer fork(ceilometer-gnocchi-dev);用量类读数仍走 Zun API。

## 八、验证

改了 capsule schema / driver 加载 / CRI 版本,需要证明 API 契约没破:
`zun-tempest-plugin` 的 `test_capsules.py` 是最贴近我们用法的一组。

## 2026-12-30 主机回来时清掉不属于它的东西（启动清理、本机身份文件）

主机离线期间，它上面的容器可能已被主人删除，或已在别的主机重新启动。它的运行时不知道：沙箱还在；Docker 主机上带重启策略的容器，dockerd 一启动就自己拉起来，与 zun-compute 无关。

- **判断规则（两种驱动相同）**：运行时里带 Zun 标记的对象（CRI 沙箱的 owner 标签；dockerd 里名为 `zun-<uuid>` 的容器），数据库里没有这一行、行的 `host` 是别的主机、或 `host` 为空，都不是本机的，删除。只查运行时里有的那些 uuid（`hosts_of_containers`），不再每轮读全库的容器和胶囊。数据库读不到时什么都不删。
- **启动时做一次**：在恢复任何容器之前、开始接收请求之前（`init_containers` 最前面；RPC 监听在它之后才开始），不设最小存在时间，因为服务没起来的主机上不会有正在创建的对象。之后每个周期（`reclaim_orphan_containers_interval`）照旧做，仍带最小存在时间。开关沿用 `[compute] reclaim_orphan_containers`（`off` 时启动也不做）和 `reclaim_orphan_containers_dry_run`。
- **Docker 驱动补上的一半**：原来只清“containerd 里有、dockerd 不认识”的任务；dockerd 认识而没有任何行指向本机的容器，没有代码处理。现在处理。只从 dockerd 里删容器，不动端口和卷（它们属于那一行，不管它现在在哪）。
- **删不掉不挡启动**：启动时某个对象删除失败，记 ERROR，服务照常启动，周期任务会再试。
- **本机身份文件** `[compute] identity_file`（默认 `$state_path/compute_id`，必须在主机自己的磁盘上；置空则不比对）：内容是本机 compute node 记录的 uuid。第一次启动遇到记录时写下，以后每次启动、发第一次心跳之前比对。不一致（主机名改了、被别的机器占用、连到了别的云的数据库）时进程以状态 1 退出，不发心跳，不删任何东西；错误信息里写明两个 uuid 和文件路径。原因：启动清理是照记录删运行时的，拿错记录会把本机的容器全删掉。确认记录是对的、要以这个主机名重新开始时，删掉该文件。Nova 的 `compute_id` 是同样的用途。
- **没有文件、也没有记录、运行时里却有我们的对象**：不启动、不删除（`HostHoldsWhatNoRecordKnows`）。新主机不会有这些对象；有，说明主机名变了或连到了别的云的数据库，而且恰好还没有身份文件（新版本第一次启动的每台主机都是这样）。不拦的话，这一轮会把它们全部当成“没有行”删掉，随后新建的记录又会被写进文件，从此看起来一致。这一项要问运行时，只在 worker 里查（父进程在 fork 之前不能碰 gRPC），所以表现为 worker 反复启动失败、无心跳，而不是整个进程退出。运行时问不到时同样不启动。
- **查不出来的一种**：没有文件，而库里恰好有同名主机的记录（同名被别的机器占用，或另一套云里有同名主机）。会记下那条记录的 uuid，然后按它清理。**第一次上线先把 `[compute] reclaim_orphan_containers_dry_run` 设为 true 跑一轮**，看日志里 `would reap` 的名单，核对无误再关掉演练。
- **没有做的**：Docker 容器的重启策略仍交给 dockerd，所以主机重启后到 zun-compute 启动之前，旧容器会先跑一小段时间。
- **已知问题（kuryr，未处理）**：从 dockerd 删除容器时，kuryr-libnetwork 的 `ReleaseAddress` 按 IP 找到 Neutron 端口并清空它的 `device_owner` 和 `binding:host_id`，不看端口现在绑在哪台主机。现在没有影响（Zun 没有搬迁）；以后做 Docker 容器的疏散时，如果新主机沿用同一个端口，旧主机的清理会把新副本的端口解绑。CRI 路径（zun-cni）只在本机拔接口，不改端口的绑定主机。
- 测试床实测（node-04 CRI、node-06 Docker，2026-12-30）：旧代码下 dockerd 自行拉起全部三个带重启策略的容器，zun-compute 启动后不清任何残留，周期任务约 10 分钟后只清掉了“没有行”的 CRI 沙箱；新代码启动约 4 秒内清掉全部五个残留，本机名下的三个不受影响；身份文件改错后进程退出、无心跳、不删除。没有真实断电重启（用停 dockerd 并杀掉容器进程模拟）。

### 2026-12-30 胶囊列表按主机和标签过滤(1.83)

主机故障迁移的调用方(Masakari)要问"这台主机上带某个标签的胶囊有哪些"。容器列表早就能按 `host`、`labels` 过滤,胶囊列表收下这两个参数却不理会,返回全部。

- 1.83 起 `GET /v1/capsules` 认 `host=` 和 `labels=`,写法与容器列表相同:`labels=k=v,other`,只写键表示"有这个键",多项要同时满足。
- 标签是查出一页后再筛的(与容器列表一样),所以一页可能不满 `limit` 而仍有 `next`:翻页以有没有 `next` 为准。`labels` 不能与 `fields=` 同用(400),`host` 可以。
- 1.82 及以前的调用方行为不变(两个参数照旧被忽略)。
- 只读,不涉及搬迁。测试:`zun/tests/unit/api/controllers/v1/test_capsules_of_a_host.py`。

### 2026-12-30 主机回来后由 zun-compute 拉起 Docker 容器(`start_containers_the_daemon_left`)

dockerd 一启动就按重启策略把容器拉起来,早于 zun-compute 核对记录:主机断电期间已搬到别处的容器会在两台主机上同时运行。做法(主机故障迁移设计 §5.9 做法 D,用户 12-30 批准):

- dockerd 用 `--restart=false` 启动(29.8.2 仍接受,提示已弃用;实测带上后一个都不拉起)。它只关掉"dockerd 启动时自动拉起",运行中容器退出后的自动重启不受影响。
- `[compute] start_containers_the_daemon_left = true`(默认 false):zun-compute 启动时,先做启动清理(删掉记录不在本机的),再把 dockerd 本来会拉起的拉起来——`always` 一律拉起;`unless-stopped`、`on-failure` 只在主机宕掉前记录为 Running 时拉起;没有策略的不拉起。只对 Docker 驱动生效(驱动属性 `daemon_starts_containers`)。
- **没起来的会重试**(2026-12-31,tk-001-002 断电演练发现):主机开机时 zun-compute 比本机的网络代理早就绪约一分半,第一次启动因端口绑不上失败(`vif_type(binding_failed)`),只试一次,`always` 的容器就一直停着。现在没起来的按 5、10、20 秒、之后每 30 秒再试,直到启动或超过 `[compute] start_containers_the_daemon_left_within`(默认 900 秒,0 = 只试一次),超时在 zun-compute 日志里记 ERROR。不问在等什么,启动成功就是条件齐了。每轮各容器同时试;容器已删除、已搬走、已在运行或带任务状态时不再试。每次尝试记一条属于容器所有者的 `start` 操作记录(之前这条路径没有记录,失败时日志里是 `ContainerActionNotFound`,盖住了真正的原因)。
- 两个要一起开:只开 dockerd 的参数,主机重启后容器没人拉起;只开 Zun 的开关没有坏处(容器已在运行就不动)。
- 局限:只重启 dockerd、不重启 zun-compute,且没开 live-restore 时,容器会停着直到 zun-compute 重启。开了 live-restore 则容器不受 dockerd 重启影响。
- 配套:kuryr-libnetwork `c7360d3`(fivetime/2026.2)——dockerd 启动时会对每个已死容器向 Kuryr 释放地址(实测),Kuryr 原来不看端口绑在哪台主机就解绑或删除;现在端口绑在别的主机时不动。
- 测试床实测(node-06,模拟重启):搬走的容器在启动清理里被删、没有运行过,端口仍绑在新主机;always、unless-stopped 的由 Zun 拉起;无策略的保持 Stopped。没有真断电测试,未上 tk-001-002。
- 测试:`zun/tests/unit/compute/test_started_again_after_the_host.py`。

### 2026-12-30 主机什么时候可以放行(`cleaned`、`moves_to_clean`、`if_cleaned`,接口 1.84)

被强制下线(`forced_down`)的主机重新上电后,放行方(openstack-interlock 的放行侧)要知道它可以重新接活了。三个条件,都不比较时间:

- `fenced` 为假:又收到它的心跳了(1.81 已有)。
- `cleaned` 为真:这次启动以来,它已经把记录不在本机的东西全部删掉。
- `moves_to_clean` 为 0:从它搬走的容器和胶囊,在它上面都清干净了。

实现:

- 数据库迁移 `e3a7b5c9d1f2`:`zun_service.cleaned`(默认假),新表 `container_move`(搬迁记录;`under_way` 列唯一,保证同一对象同时只有一条未结束的搬迁)。**上线要先跑 db sync。**
- `cleaned` 什么时候变:设 `forced_down` 为真时置假(已经为真时再设也一样)。`fenced_at` 只在为空时才记:仍是 `fenced` 时再设不重新计时,主机回来过(心跳清空了它)之后再设才重新记——以前对象层在值没变时根本不写库,这种"回来过又失联"的重设不会生效;zun-compute 每次启动的第一次心跳和"置假"在同一次更新里写;清理一轮**全部删净**后置真(启动那一轮和以后的周期轮都算)。有删不掉的、读不到数据库、只演练(`dry_run`)、关掉、或 `docker_only` 而本机还有别的驱动没看,都不置真。
- 启动顺序改为:核对本机身份 → **同步写第一次心跳(写不成每 5 秒重试,期间什么都不启动)** → 启动清理 → 恢复/拉起容器 → 监听 RPC。以前第一次心跳是定时任务,和清理谁先谁后没有保证。
- `PUT /v1/services/force_down`:`forced_down=false` 可带 `if_cleaned=true`,在同一个事务里核对三个条件,不满足返回 409、不清除。清除改由单独的策略 `zun-service:clear_forced_down`(默认管理员)把关,设置仍是 `zun-service:force_down`。
- `GET /v1/services` 多 `cleaned`、`moves_to_clean` 两个字段(对所有版本都返回)。
- 搬迁记录现在还没有人写(搬迁接口未做),所以 `moves_to_clean` 目前恒为 0;清理一轮开始前先读本机的未清记录,删净后才标记已清。
- 测试:`zun/tests/unit/compute/test_a_host_says_when_it_is_clean.py`。

### 2026-12-30 胶囊搬迁(`evacuate`、`/v1/moves`,接口 1.85)

宿主机断电后,把上面的胶囊在另一台主机上重新建起来:端口不换(IP、MAC、安全组不变),Cinder 卷改挂到新主机,容器里的东西全部重新开始(可写层和 emptyDir 不保留,用户 12-29 定)。Zun 不看标签、不知道上层跑什么,谁该搬由调用方(Masakari)决定。

**接口**(默认只有管理员:策略 `capsule:evacuate`、`move:get_all`)

- `POST /v1/capsules/<id>/evacuate`:受理返回 202 和搬迁记录。可选 `host` 指定目标。**重复调用返回同一条记录,并把搬迁从上一步停下的地方接着做**——Zun 不为搬迁另设后台任务,调用方每隔一段时间再问一次就是推进器。
- `DELETE /v1/capsules/<id>/evacuate`:放弃搬迁,202。从没搬过 404;已经搬完 409(不退回);重复放弃结果相同。pecan 把 DELETE 的自定义动作读成 `/capsules/<动作>/<id>`,与 POST 相反,所以控制器里单独接了这条路径。
- `GET /v1/moves`:字段 `uuid, resource_uuid, resource_type, source_host, dest_host, status, reason, detail, created_at, updated_at, finished_at, source_cleaned`;过滤 `source_host, dest_host, status(逗号分隔), resource_type, resource_uuid`;分页 `limit, marker(搬迁 uuid), sort_key, sort_dir`,`next` 带全部条件。
- 不搬的返回 409,`errors[0].code` 原样给出(不加 `container.` 前缀),按下面的顺序取第一个成立的:`move.host-not-fenced`、`move.fenced-too-recent`(同时给 `retry_after` 秒数和 `Retry-After` 头)、`move.finished`、`move.being-deleted`、`move.no-compatible-host`;`move.busy` 已定义,目前没有路径返回它。
- 1.85 之前的版本这三个地址都是 404。

**状态**:`claimed → releasing → scheduling → rebuilding → done`;放弃:`abandoning → abandoned`;`error`:新主机上遇到"重试也没用"的失败(镜像不存在或无权拉取、镜像名无效、命令/用户/组在镜像里找不到、挂载路径无效、共享卷证书被拒;清单在 `reasons.will_not_mend()`)时,先删沙箱、卸卷、删占用,再把胶囊置 Error(`status_reason` 就是那条原因),搬迁以 `error` 结束,`reason` 为 `move.cannot-be-made`,`detail` 是原因。卷没放开就不写,留在 rebuilding 下次再来。其它失败照旧重试。

| 步骤 | 谁做 | 做什么 | 中断后 |
|---|---|---|---|
| claimed | zun-api | 一个事务里:锁住旧主机的服务记录,核对它被强制下线且已静默满 `[DEFAULT] host_down_after` 秒(按数据库时钟),写搬迁记录,清空胶囊的 `container_id`,状态置 Rebuilding | 重复调用拿到同一条记录 |
| releasing | zun-api | 在 Cinder 里结束旧主机的挂接(按成员容器 uuid 找到那一条,multiattach 的其它使用者不动),全部成功后才清掉卷记录里的连接信息 | 重做,已结束视为成功 |
| scheduling | zun-api | 先删旧的 placement 占用,再调度(排除旧主机;可用区和 CPU 架构取旧主机的,因为创建时的调度要求没有保存) | 没有空位就停在这里,`detail` 写明,下次再问时重试 |
| rebuilding | 新主机的 zun-compute | 把 `host` 改成新主机并通知它;它按记录挂卷、建沙箱(端口随之改绑)、重跑 init 容器、拉镜像、建容器 | 失败不删任何东西,留在 rebuilding,`detail` 和胶囊的 `status_reason` 写原因;再问一次就再试一次;zun-compute 重启后自己接着做 |

- **两个调用方同时推进同一条搬迁**:推进的一方每一步都会写这条记录;60 秒内被写过的记录算"有人在做",后来的只返回记录不动手(`lease_move`)。
- **卷**:挂卷时把本机的 connector 存进连接信息(与 Nova 相同),这样别的主机能告诉存储后端"把哪台主机关在外面"。**此前挂上的卷没有存**,搬迁时只结束 Cinder 的挂接、记一条警告;按主机授权的后端(NVMe-oF、iSCSI)上旧主机的授权会留着,RBD 不受影响。搬迁不走创建时的挂卷路径:那条路径在挂卷失败时会删掉 Zun 自己建的卷,而这里每个卷里都是用户的数据。
- **放弃**:新主机还没接手时由 zun-api 收尾(放卷、删占用、胶囊置 Error);新主机已接手时由它收尾(先打断正在进行的重建,删沙箱、卸卷、删占用,再置 Error),**卷没确认放开之前不写 Error**,停在 `abandoning`,再放弃一次就再试一次。端口不删也不解绑,随胶囊删除。胶囊的 `status_reason` 是 "Its host failed and it could not be started on another"(kubezun 若要识别这句,改之前先告知 kubezun-dev)。
- **旧主机回来**:搬迁没结束时胶囊的 `host` 可能还是旧主机。它启动时不把这种胶囊当成自己的(不续建——续建会走"创建失败"的收尾,把端口删掉),留在它上面的旧沙箱照常被启动清理删掉(`taken_from`)。读不到搬迁记录时一个胶囊都不续建。
- "已结束"的判断从 CRI 驱动里搬到 `zun/container/ended.py`,接口和驱动用同一份,只读记录不问运行时。

- **正在创建的胶囊不搬**(设计 §5.7):照样占住(这样旧主机回来时会清掉它已经建出的部分),放卷、删占用后置 Error,搬迁记录直接以 `abandoned` 结束,`reason` 是 `move.was-being-created`。所有成员都没有 `started_at` 时,`status_reason` 用现有的"沙箱没有启动"那一句(kubezun 据此重建),否则用上面那句。**已经是 Error/Dead 的胶囊**不搬,返回 `move.finished`(调用方跳过,不算失败)。

- **搬迁途中被删除**:胶囊记录被删时,它正在进行的搬迁在同一个事务里以 `abandoned` 结束,`reason` 为 `move.deleted`(测试床实测发现:原来记录会一直停在 rebuilding,调用方白等,旧主机的"待清理搬迁数"也永远不归零)。
- **主机确认断电后删除胶囊**(`Mover.delete`):DELETE 发现主机不在线时,如果主机已确认断电并静默满 `host_down_after`,就按搬迁的办法接管(写一条搬迁记录,`reason` 为 `move.deleted`,旧主机回来时据此清理残留),放开旧主机挂着的 Cinder 卷,把记录交给一台在线的 zun-compute,由它走普通删除(没有沙箱的胶囊:删端口、删随胶囊建的卷、释放占用、删记录)。返回 204,和平时一样只表示已受理。主机只是失联、断电不足时间、卷没放开、或另一台主机正在重建它时,仍返回 409,删除意愿留在记录上。正在等空位的搬迁会被这次删除取代。权限不变,租户自己的凭据就能删。普通容器同样处理(两种驱动都一样:记录交到在线主机后,那台主机上没有这个容器,删除只剩释放端口、卷和记录),并且不再按记录上的状态拒绝——主机断电后"运行中""创建中"都不会再变,带不带 `stop`/`force` 都能删,也不先发停止消息。在线主机替别的主机删除时,不去拆那台主机自己挂的卷(本地盘、宿主机挂载的共享),只删映射记录。普通容器在主机只是失联时的 DELETE 不留删除意愿(一直如此),所以自动补做只对胶囊有效:容器要在主机被确认断电后再发一次 DELETE。

**普通容器的搬迁(第一版)**:`POST/DELETE /v1/containers/<id>/evacuate`(策略 `container:evacuate`,默认仅管理员),状态、原因码、`GET /v1/moves` 与胶囊相同(`resource_type` 为 `container`)。规则:
- 只搬到**用同一种容器驱动**的主机(compute_node 新增 `container_driver` 列,docker 或 cri,由主机上报;迁移 `f4b8c6d0e2a3`)。旧主机在升级前就断电、没上报过驱动的,按"没有同类主机"拒绝(`move.no-compatible-host`)。
- 只搬断电时在运行(Running/Paused/Restarting)的,搬过去从镜像重新建并启动,端口、地址和卷不变,可写层丢失。已停止、只创建未启动、Error 的不搬(`move.finished`),留在原主机,主机回来后照旧,或在主机确认断电后删除。正在创建的写成 Error(`move.was-being-created`)。
- 新主机不走创建/重建的代码路径:那条路径失败时会把容器置 Error 并删掉为它建的卷。这里失败只留给下一次重试;重试也没用的原因(镜像不存在等)才写成 `error`/`move.cannot-be-made`。
- 没做:按原镜像摘要拉取(现在按记录上的镜像名和拉取策略);新主机上一次失败留下同名容器但没记下 id 时要等孤儿清理。主机只是失联时收到的 DELETE,删除意愿留在记录上;主机后来被确认断电,任何一台在线的 zun-compute 每 120 秒查一次已断电的主机(一条通常查不到东西的小查询),把这些胶囊照同样的办法删掉,不需要调用方再发。几台主机同时做、或和请求撞上时,靠搬迁记录的租约只让一个去做。
- **胶囊的 `move_status`**(查看和列表里都有,租户可读):空、`moving`(正在别的主机上重建)、`waiting`(暂时做不下去、会重试,原因看 `status_reason` 或搬迁记录)、`failed`(搬迁被放弃或做不成,胶囊是它留下的 Error)。只对状态是 Rebuilding/Creating/Error 的胶囊查搬迁记录,一页一次查询;其余的不查,所以平时的列表不多一次查询。带 `fields=` 的列表不给这个字段。

**还没做的**:宿主机挂载的共享卷要撤掉旧主机那条 `/32` 授权;放弃后 `host` 仍是旧主机的胶囊,要等"主机 DOWN 时允许删除"做完才能在旧主机回来前删掉;容器(非胶囊)的搬迁;容器(非胶囊)的 `move_status`。**升级顺序**:zun-compute 先于 zun-api,否则旧的 zun-compute 不认识 `capsule_move`。

测试:`zun/tests/unit/db/test_a_move_is_taken_once.py`、`compute/test_a_capsule_is_moved.py`、`compute/test_a_moved_capsule_is_made_here.py`、`api/controllers/v1/test_moves.py`、`volume/test_released_from_a_host_that_is_off.py`。测试床上还没跑过(12-30 测试床 01 迁移中)。

## 胶囊创建去重:`client_token`(接口 1.86,2026-12-30)

给替别的系统建胶囊的调用方用(kubezun 用 Pod 的 uid):应答丢了重发一次,不会建出两份。

- `POST /v1/capsules` 的请求体里,与 `template` 并列,可选的 `client_token`(字符串,1–255)。低于 1.86 带它返回 400。
- 同一项目里唯一,由数据库的唯一约束保证(`container` 表新增一列 `client_token`,约束 `uniq_container0project_id0client_token`;
  迁移 `a1c5e7d9f3b4`)。**不复用 `name`**:名字是先查后插,两个请求同时到会都通过。不带标识的行不受约束(唯一键允许多个 NULL),
  docker/podman 网关和普通容器不受影响。
- 重复时返回 409,`code` 固定为 `capsule.duplicate-client-token`,同一个错误对象里带 `uuid`(已有那个胶囊的)。第二次请求什么都不留下
  (记录、成员、配额占用都随事务回滚)。调用方应接管那个胶囊;它若正在删除,等它消失后再建。
- 胶囊真删行,所以删掉后标识立即可以再用。
- GET 和列表里回显 `client_token`,没带的为 null(和本 fork 其它新增字段一样,不按请求版本隐藏)。
- 对象版本没有加(`ContainerBase` 多一个字段,仍是 1.52/1.10,理由见 `objects/container.py` 的说明):新旧节点混跑时旧节点忽略它。
- 实现:`dbapi.create_container` 插入被唯一键拒绝、事务回滚后,再查 (project_id, client_token) 是谁,抛 `DuplicateClientToken(uuid=…)`;
  API 的错误输出多带一个 `uuid`(`common/exception.py`、`api/middleware/parsable_error.py`)。

## 胶囊自己的地址写进环境变量和命令:`address_placeholders`(接口 1.87,2026-12-30)

给 kubezun 的 `status.podIP`/`status.podIPs` 环境变量用:Pod 的地址在请求建胶囊时还不知道,而变量可能被别的变量、命令、参数引用。

- 胶囊模板的 `spec.address_placeholders`:对象,键是调用方自己随机生成的占位串(32 位小写十六进制,128 位随机,避免和租户文本撞上),
  值是 `podIP`(第一个地址)或 `podIPs`(全部,逗号分隔);最多 16 个。低于 1.87 带它返回 400;键或值不合规返回 400。
- CRI 驱动在**沙箱已有地址之后、创建每个成员容器之前**(`_get_container_config`)把占位串替换掉,范围只有:环境变量的值、
  entrypoint、command(主容器和 init 容器都一样)。探针和生命周期钩子不替换(kubelet 也不替换)。
- **数据库里保留占位串**:成员重启/重建时重新替换,用的是当时的地址;搬迁后地址不变,结果也不变。
- 地址的取法和顺序在 `zun/container/cri/placeholders.py:pod_addresses`:网络按键名升序,每个地址族取第一个非空地址,IPv4 在前。
  ⚠必须和 kubezun 的 `zun.PodAddresses`(`pkg/zun/status.go`)一致,否则 Pod 状态里写的地址和容器里拿到的不同。改一边要同时改另一边。
- 胶囊还没有地址就要建成员时报错,不带着占位串启动。
- 占位表不在 GET/列表里回显(只有调用方和节点用得上)。存在 `container` 表的 `address_placeholders` 列(迁移 `b2d6f8a0c4e5`);对象版本不加。
- 只有 CRI 路径(胶囊)支持;Docker 驱动的普通容器没有这个字段。`status.hostIP` 仍然拒绝(在 kubezun 一侧)。

## 主机回来后拆掉已搬走的卷留在本机的连接(2026-12-30)

- **问题**:搬迁只在 Cinder 里结束旧主机的挂接,不在旧主机上做任何事(按"它已断电"处理,断电后设备自然消失)。但主机可能只是被误判为断电(或 zun-compute 停了、虚拟机被杀):它回来时块设备还映射着。没有人写它,所以不会双写,但后端把它算作一个客户端,这块卷之后删不掉。以前主机回来的清理只收沙箱,不看这些映射就报 `cleaned`。测试床 12-30 在 06、04 各见一次。
- **做法**:
  - 搬迁在放开卷**之前**把旧主机连着的卷记到搬迁记录上(`container_move.source_volumes`:卷 id、连接类型、后端里的名字 `池/镜像`;不存连接凭据)。只追加不覆盖,重试不会丢。"主机断电后删除"走的是同一步,同样记录。这一列不在 `GET /v1/moves` 里显示。
  - 主机回来的清理(启动时和之后每轮)在沙箱全部收走之后,按这些记录在本机找对应的 RBD 映射(读 `/sys/bus/rbd/devices`,不依赖 `/dev/rbd/<池>/<镜像>` 链接),先卸掉本服务挂载目录(`[volume] volume_dir`)下的挂载,再 `rbd unmap`。**有一个拆不掉,或者查不了,就不报 `cleaned`**,下一轮再试。
  - 不动的:本机有容器现在正连着这块卷的(搬回来了,或别的容器也挂了);挂在别处的(不是本服务挂的,记为没拆掉);正被打开的(内核会拒绝 unmap)。只按搬迁记录找,不按镜像名猜——同一台主机上别的组件也可能映射卷。
  - 非 RBD 的连接类型这里不会找:只记一条警告,不因此卡住放行(否则主机永远等人处理)。
  - 演练模式(`reclaim_orphan_containers_dry_run`)和清理关闭时不碰卷。
- 数据库迁移 `c3d7f9a1b5e6`(`container_move` 加一列)。**上线要先跑 db sync。** 这一版之前做的搬迁没有记录,留下的映射不会被拆。
- 文件:`zun/volume/left_behind.py`、`zun/compute/move.py`(`_release`)、`zun/compute/manager.py`(`_moved_volumes_are_let_go`)。

## 按标签列表带 limit 时一页补满(2026-12-30)

- 标签过滤是取出一页之后做的,所以以前带 `labels` 和 `limit` 时,一页可能少于 `limit` 甚至为空,而后面还有。现在 `list_containers` 会接着取下一页,直到凑满 `limit` 或取完(`zun/db/sqlalchemy/api.py`)。调用方按"不足一页就是最后一页"判断时不再漏。

## 胶囊失败在哪个容器上:`failed_container`(接口 1.88,2026-12-31)

- **起因**:胶囊的 `status_reason` 是整个胶囊的一句话,失败时所有还没跑过的成员又都标成同一句,上层(kubezun)只能猜是哪个容器。
- **做法**:胶囊上加可空字段 `failed_container`。创建、重建(沙箱死后重做、停止后再启动)、搬迁到新主机这三条路径上,**正在处理某个成员时**出的错(它的镜像拉取、创建、启动、挂载路径准备、init 容器运行失败)记这个成员;沙箱、网络、调度、卷挂接等不属于某个容器的失败记空,不猜。
  - 值是**模板里给的容器名**。Zun 给成员另起名字(`capsule-<胶囊名>-<随机>`,一台主机上不重名),模板里的名字以前直接丢了,现在存在成员的 `given_name` 列里(不在接口里显示)。模板没给名字、或这一版之前建的胶囊,退回成 Zun 起的名字(就是成员列表里显示的那个)。
  - 每次尝试按这次的结果写:上次是某个容器、这次是沙箱失败,就变回空;成功后清空。重建反复失败时不会先清再写(否则每次尝试都闪一下,和 `status_reason` 同理)。
  - 成员按模板顺序逐个处理(init 在前),第一个失败就中止,所以记的是**先失败的那个**,后面的没试过。
  - init 容器或 sidecar 在重试期间(胶囊仍是 Creating,`status_reason` 是 "…; trying again in N seconds")也写上它的名字,init 全部通过后清空。
  - 为删除而放弃的创建(`CapsuleCreateAbandoned`)不算失败,不记名。
- **传递方式**:出错的地方把名字挂在异常对象上(`reasons.failed_on`),写胶囊状态的地方读出来(`reasons.failed_container_of`),所以管理器不需要知道驱动内部。
- 不改的:`status_reason` 的句子、成员的状态(`_fail_unfinished_members`)。只有 CRI 驱动会写;Docker 的胶囊驱动不写,一直为空。postStart 钩子这个 fork 没有实现。
- 和其它新增字段一样,不按请求的接口版本隐藏。
- 数据库迁移 `d5e9a3c7b1f2`(`container` 加两列)。**上线要先跑 db sync。**
- 文件:`zun/compute/reasons.py`、`zun/container/cri/driver.py`(`_failing_names`、`_name_given`、`create_capsule`、`_run_init_members`、`_wait_to_retry`、`_rebuild_under_lock`、`_rebuild_capsule`)、`zun/compute/manager.py`(`_do_capsule_move`)、`zun/api/controllers/v1/capsules.py`。

## 胶囊停止时给容器宽限期(接口 1.89,2026-12-31)

- **起因**(kubezun-dev 在测试床实测):删除胶囊时直接 `StopPodSandbox`,containerd 对沙箱里的容器用的超时是 0,等于直接 SIGKILL——Pod 写了 `terminationGracePeriodSeconds: 20`、容器捕获 TERM 会打印,删除时日志里什么都没有。数据库这类程序每次删除都相当于断电。
- **接口**:
  - 胶囊模板 `spec.terminationGracePeriodSeconds`(整数 ≥0,可空),存在 `container.grace_period`。
  - `DELETE /v1/capsules/{id}?grace_period=N`(整数 ≥0),盖过模板的值。`0` = 发 TERM、给 2 秒;立即杀只留给 `force`。
  - 已经在停的胶囊再收到更短的值会提前结束;更长的值不起作用。
  - **模板没写、删除也没带 = 和以前完全一样**(立即停;有 sidecar 的仍按原来写死的 10 秒顺序停)。行为变化由调用方选择:别的调用方的胶囊里常见 `sh -c sleep` 这类不处理 TERM 的主进程,默认改成等待会让它们每次删除都等满。kubezun 自己在模板里填 K8s 的默认 30 秒。
  - 新的输入(模板字段、删除参数)在 1.89 之前会被拒绝(400)。
- **做法**(`zun/container/cri/driver.py` `_stop_within`):先对每个在运行的成员各自 `StopContainer(timeout=剩余时间)`,全部结束后再停沙箱。主容器同时停、每个都拿到完整的宽限期(不是一个接一个累加);然后 sidecar 按启动的逆序停,用剩下的时间;任何一个都至少留 2 秒(和 kubelet 一样)。这里出任何错都不挡删除,沙箱的停止照常进行。
  - "再发更短的值":`hurry_stop` 在 RPC 入口直接置位(和 `abandon_create` 同一个办法,因为第二个删除排在第一个的锁后面),对还没停完的容器并行再发一次更短超时的 `StopContainer`,运行时按两者中较早的那个杀。
  - 探针失败停容器:用探针自己的 `terminationGracePeriodSeconds`,没有就用胶囊的,都没有还是原来的 10 秒。
- **线程**:带宽限期的删除不进操作线程池(`spawn_worker`,和跑 init 容器的创建一样在自己的线程里),否则几个宽限期一小时的胶囊就能把一台节点的其它操作全堵住。线程数不超过本机胶囊数。
- **上限**:`[compute] capsule_grace_period_max`(默认 3600 秒),超过按上限算。等待期间胶囊照常占着地址和节点配额。
- **不等宽限期的路径**:`force` 删除、主机断电后的搬迁和回来后的清理、孤儿清理、创建失败的回收、已结束胶囊的释放。
- **没做的**:主容器都结束后停 sidecar(`_stop_sidecars`)、创建期间 sidecar 重试的丢弃(`_discard_for_retry`)仍是写死的 10 秒;胶囊的"停止"操作不在这次范围内;preStop/postStart 钩子是接下来两步。
- 数据库迁移 `e7f1b5d9c3a4`(`container` 加一列)。**上线要先跑 db sync。** RPC:`container_delete` 多一个可选参数 `grace_period`,只在有值时才发,所以先升 API、后升 compute 的那段时间里,不带宽限期的删除不受影响;带了的会被旧 compute 拒绝。

## 胶囊容器的 preStop 钩子(接口 1.89 的第二部分,2026-12-31)

- 模板里容器(和 `restartPolicy: Always` 的 init 容器,即 sidecar)可以写 `lifecycle.preStop`,恰好一种处理方式:`exec{command}`(在容器里执行)或 `sleep{seconds}`。普通 init 容器写了就 400。**不接受 `httpGet`**:胶囊的地址在租户网络里,宿主机到不了;和探针一样,由上层(kubezun)把 httpGet 改写成用探针辅助程序的 exec。所以只声明了钩子、没有探针的容器现在也会挂上探针辅助程序(`probe_helper_path`)。`postStart` 是下一步,现在写会被拒绝(400),不会被悄悄忽略。存在成员的 `healthcheck.k8s_hooks`。
- 什么时候执行:删除胶囊(带宽限期且大于 0)、liveness/startup 探针失败停容器。容器自己退出、宽限期为 0、没有宽限期的删除不执行。
- 时间:钩子耗时算在宽限期里;执行完再发 TERM,至少还留 2 秒。钩子最多跑到宽限期用完(exec 的超时就是剩余时间)。sidecar 的 preStop 和主容器的同时开始(和 kubelet 一样),只有它的 TERM 等到轮到它才发。删除中被要求更快结束时,正在跑钩子的容器同样会被提前停。
- 失败不影响停止,只记数:成员 `healthcheck.k8s_lifecycle` 里的 `pre_stop_failures`(只增不减,容器重启也不清)、`pre_stop_failed_at`、`pre_stop_failure`(`exited` / `timeout` / `could-not-run`)。**钩子的输出不进记录也不进 `status_reason`**(可能含密钥,kubelet 也不给)。
- 胶囊显示 `grace_period`:实际会给的秒数,即模板的值和 `[compute] capsule_grace_period_max` 取小(用的是 zun-api 自己读到的配置,各节点配置不同时以节点为准);模板没写为 null。上层据此告诉租户"被截断了"。
- 文件:`zun/container/cri/driver.py`(`_run_hook`、`_stop_within`、`_stop_at_once`、`_before_it_is_stopped`、`_probe_helper_mount`)、`zun/api/controllers/v1/capsules.py`、`schemas/parameter_types.py`、`views/capsules_view.py`。没有新的迁移。

## 胶囊容器的 postStart 钩子(接口 1.89 的第三部分,2026-12-31)

- `lifecycle.postStart`,形式同 preStop(`exec` 或 `sleep`,不接受 `httpGet`,由上层改写)。
- 在 `StartContainer` 之后立即执行(`_create_container` → `_after_it_started`),此时还没记录启动时间、下一个容器还没创建——和 kubelet 一样,postStart 没结束容器不算启动完。首次创建、sidecar、重建、探针/退出后的重启都走这里,所以每次重启都会再跑。只对胶囊成员,Container API 的容器没有钩子。
- 没有自己的超时(实现上 3600 秒放弃,`POST_START_LONGEST`);删除不等它:删除标记胶囊后 0.5 秒内中断,沙箱一停钩子也就结束。
- 失败:先跑该容器的 preStop,再停容器(时间=胶囊宽限期,没有则 10 秒),记数 `post_start_failures` / `post_start_failed_at` / `post_start_failure`(同 preStop,只增不减、不含输出)。之后:
  - 胶囊 `restartPolicy: Never` 且不是 sidecar:抛 `PostStartHookFailed`,胶囊 Error,`failed_container`=该容器的名字,`status_reason` 固定句式 **`PostStart hook of container <name> failed: <why>`**(`<name>` 是模板里的名字,`<why>` 是 exited / timeout / could-not-run)。⚠ kubezun 按这句话读,改之前先告诉 kubezun-dev。
  - 其它策略、以及任何 sidecar:不抛错,后面的容器照常创建;被停掉的容器由原有的"容器退出后按退避重启"接手,重启时再跑 postStart。⚠ OnFailure 下如果容器收到 TERM 后以 0 退出,就不会再重启(和 kubelet 一致)。

- 补充(同日):①带宽限期删除一个**还在创建中**的胶囊时,正在运行的普通 init 容器也先收到 TERM、得到宽限期(以前创建被删除打断后直接拆沙箱,init 容器被直接杀掉)。做法:删除先把时间告诉驱动(`hurry_stop` 记在 `_asked` 里),再打断创建;创建在 `_undo_create` 之前调 `_stop_what_runs_of_abandoned`。重建(rebuild)被打断的路径没有改。②`restartPolicy: Never` 的胶囊因 postStart 失败时,先把该容器的启动时间、结束时间和退出码写到成员记录上再报错。

## 心跳间隔可配置(2026-12-31)

- `[DEFAULT] service_heartbeat_interval`(默认 60,和以前一样):服务写心跳的间隔。以前写死在 oslo 周期任务的默认间隔上(60 秒),`periodic_interval_max` 调不动它。
- 实现:`zun/servicegroup/zun_service_periodic.py` 在实例上覆盖 `update_zun_service` 的 spacing(装饰器的 spacing 在类定义时就定了,那时还没读配置),并让定时器最长睡眠不超过心跳间隔。心跳仍是独立的定时器、一行一条 UPDATE,不并入 manager 的周期任务(kubezun-dev 12-31 压测:manager 的周期任务忙时会晚 17–21 秒,心跳不会)。
- 配套:`service_down_time` 是"判定方"读的(zun-api、调度、选主机、搬迁选目标都走 `zun/api/servicegroup.py`),每个服务要配成一样,取心跳的 3 倍。`host_down_after`(120,下限 70)没有动:它决定何时可以把容器在别处重建,是另一个决定。
- 测试床:心跳 20、`service_down_time` 60。生产未改。

## 同一工作负载同时创建的副本各落一台(调度,2026-12-31)

- 现象(测试床,kubezun-dev 报):同一个 ReplicaSet 的两个 Pod 同时创建,两个胶囊落在同一台。原因:主机是先选后占,两个请求称重时对方都还没有主机,"按主机数同一 owner 的胶囊"两边都是 0,于是和无 owner 的容器一样在最好的几台里随机挑,两副本的 Deployment 有一半概率叠在一台。
- 做法(`zun/scheduler/weights/__init__.py` `_each_of_an_owner_its_own`、`anti_affinity.py` `ahead_of`):带 `kubezun.kubezoo.io/owner-uid` 标签的胶囊不再随机。在"该 owner 胶囊最少"的那些主机里,按大家都看到的同一个顺序(权重降序、主机名),取第 `起点 + ahead` 台;`ahead` = 同 owner、比自己先建(记录 id 更小)、状态 Creating、还没有主机、建了不到 120 秒的胶囊数;起点 = owner 的 crc32 对 `host_subset_size` 取模(不同 owner 同时创建时不会都从最好的那台开始)。不加锁,不多一次查询(用的是原来就有的那次 `Capsule.list`)。
- 同日补充(kubezun-dev 四副本实测 3+1):只数已有主机的会出错——第一个已落 A、第二个还在等、第三个看到"B 最少"就去了 B,而第二个也正要去 B。现在先把排在前面、还没主机的在心里逐个放到当时最少的主机上,再给自己取最少的那台。
- 没有 owner 标签的容器和胶囊:完全不变(`host_subset_size`、`shuffle_best_same_weighed_hosts` 照旧)。
- 局限:两个请求看到的可用内存不同(中间有别的占用落地)时顺序可能不一致,仍可能落同一台;这只是软性分散,先选后占的循环没变。
- 另:测试床以前没配 `host_subset_size`(默认 1),所以同时创建的无 owner 胶囊全落最好的一台;已和生产一样配成 2。

## 胶囊列表公布主机的心跳间隔(API 1.90,2026-12-31)

- 起因:kubezun 读 `host_status`,看到主机失联后要再等一段才当它真的坏了,等多久取决于主机多久说一次话。原来这个数(25 秒)写死在 kubezun 里,只对心跳 20 秒的部署成立;在默认 60 秒的 Zun 上会把好主机当成坏的,而且两边上线的先后顺序不能错。
- 做法:每台 zun-compute 随心跳把自己实际使用的 `service_heartbeat_interval` 写进自己的服务记录(`zun_service.heartbeat_interval`,迁移 `f2c6a8d0e4b1`)。`GET /v1/capsules` 在 `capsules` 旁边多给一个 `host_heartbeat_interval`(秒),取这一页胶囊所在主机里最长的那个。
- 为什么不读 zun-api 自己的配置:间隔是 zun-compute 的配置,两份文件不一致时 zun-api 会答错,答小了正是危险方向。
- 不给这个字段的情况:这一页里有主机还没上报过(更早版本的 zun-compute)或没有服务记录;这一页没有任何胶囊落在主机上;调用者无权看 `host_status`;用 `fields` 取列表。还没有主机的胶囊不计入。失联或断电的主机保留它最后上报的数。
- 和 fork 其它新增输出字段一样,不按请求的版本号把关,任何版本都给;1.90 只是记录它出现的时间。读的一方看不到字段时应按 Zun 默认的 60 秒处理。
- 没有做:单个胶囊的 GET 不带这个数;容器列表不带。

## 心跳的写入和判定用同一个时钟(2026-12-31)

- 原来:心跳时间 `last_seen_up` 由发心跳那台主机的时钟写,判定"多久没心跳"时拿回答请求那台主机的时钟去比。两台时钟差几秒,在 180 秒的窗口里无所谓,窗口缩到 60 秒就占了不小的余量:按时发心跳的主机会被说成失联,或者失联的被说成在线。Kubernetes 的节点控制器只用观察者自己的时钟,没有这个问题。
- 现在:心跳由数据库的时钟写(和 `fenced_at` 一样),判定也按数据库的时钟。判定方每 60 秒(`CLOCK_READ_EVERY`)问一次数据库"比我快多少",之后用自己的时钟加上这个差,不是每判一个服务问一次。数据库没回答时沿用上次的差;从没问到过就用本机时钟,和原来一样。
- 新旧混跑:旧版 zun-compute 仍用自己的时钟写,效果和原来相同,不会更差。
- 没有改:`updated_at`/`created_at`(从没发过心跳的记录退回用它们)仍是写入方的时钟。

## CRI 驱动:镜像里没有指定的用户时,创建成功、启动时报错(2026-12-31)

- 起因(portainer-test,tk-001-002):`User=nosuchuser` 的容器落在 Docker 节点是 create 201、start 500、容器留着;落在 CRI 节点(zun-worker4)是 create 直接 500、容器不留。同一个客户端按落到哪台看到两种结果。原因是 docker 在启动时才查用户,containerd 在建容器时就查(`no users found` / `no groups found`)。
- 做法:普通容器的 create 遇到这两种报错时,在已建好的沙箱里造一个"占位"容器——不带用户、按镜像自己的用户,带注解 `zun.openstack.org/stands-in-without`——create 照常返回。占位容器永远不会被启动:start 看到这个注解就按原样重新建容器,运行时用它自己的话拒绝,start 失败,原因是"用户在镜像里找不到",占位容器留着,下一次 start 同样失败,容器可以查看和删除。
- 其它创建失败不变;占位容器也建不出来时照旧撤销沙箱和端口。胶囊不变(胶囊没有"建好未启动"的状态)。
- 日志:租户要的东西镜像里没有(用户、组、命令等 `will_not_mend()` 里的原因)导致的创建/启动失败,zun-compute 记 INFO、不带堆栈,不再是 ERROR;可能是节点问题的照旧带堆栈。
- 组名(同日补,portainer-test 指出):原来 `user:组名`(如 `nginx:nginx`、镜像里 `USER app:app` 之外用户自己传的)在 CRI 节点创建阶段就被拒绝,理由是 CRI 没有 run_as_groupname 字段。其实不需要:containerd 把 run_as_username 原样交给和 docker 相同的解析(`GenerateUserString` → `oci.WithUser`),它认整串 `user:group`。现在组是名字时把整串放进 run_as_username(用户是数字也一样),组不存在同样是"创建成功、启动报错"。测试床 node-04 实测:`nobody:nobody`、`65534:nobody`、`nobody:65534` 都以 uid/gid 65534 运行;`0:nosuchgroup` 启动时报"组在镜像里找不到"。附加组(group_add)用名字见下一条。
- `--group-add 组名`(同日,用户批准改成和 Docker 一致):CRI 的 supplemental_groups 只收数字,docker 是启动时在镜像的 /etc/group 里查组名。现在建容器前由 Zun 查:从 containerd 内容库里按层(从最上层往下)读镜像层的 tar 流,找到 `etc/group` 就停,解析出 {组名: 数字},把数字加进 supplemental_groups(`zun/container/cri/imagegroups.py`)。
  - 为什么读层的归档而不读解开后的目录:生产和测试床的 Kata 运行时用 erofs 快照器,镜像层在节点上是 erofs 文件不是目录(第一版读 overlay 目录,在测试床上直接报"无法读取");而且读解开后的路径等于 root 在节点上打开租户能构造的路径。归档只当数据读:不挂载、不跟随链接。`etc` 或 `etc/group` 是链接/非普通文件/超过 1 MiB 时拒绝,提示改用数字。认 whiteout(`.wh.etc`、`etc/.wh.group`、opaque)。
  - 读内容库是流式 gRPC,在 eventlet 下会卡死,所以放在已有的 commit 帮手进程里(`commit_cli` 新动作 `groups`);节点缺层时(别的镜像已解过同一层就不会拉)沿用 commit 的 `_fetch_layers` 先取回。结果按镜像 id 缓存 64 个。
  - 组不存在:抛 `unable to find group X`,走和用户不存在同一条路——创建成功(占位容器)、启动失败、原因"组在镜像里找不到"。
  - 测试床 node-04(CRI 驱动,kata-iso,erofs):`--group-add audio,video` 运行且 `id` 里有 audio;`--user nobody --group-add audio,1234` 得 `groups=18(audio),1234,65534(nobody)`;`nosuchgroup` 创建成功、启动报组找不到;数字照旧。期间 zun-compute 0 条 ERROR。
  - 代价:第一次遇到某个镜像要解压它的层直到找到 /etc/group(通常在最底层,所以大镜像要把上面的层都过一遍);只有用了组名的容器才付,之后走缓存。
- 退出码(同日,两个测试会话都指出):用户/组不存在、启动被拒后,Docker 节点的记录是 exit_code 128(dockerd 给的),CRI 节点是空,网关显示成 0,只看退出码的脚本会当成成功。CRI 驱动现在在这种启动失败时把 exit_code 记成 128。测试床两种驱动实测都是 128,75 秒后(过了一轮周期核对)仍是 128。

## CRI 驱动:主人启动容器时重启计数清零(2026-12-31)

- 起因(portainer-test,zun-worker4,可稳定复现):手动 stop 再 start 后 RestartCount 仍是旧值。docker 在主人启动容器时把 RestartCount 清零;CRI 驱动的计数(`k8s_probe_state.restarts` 和记录上的 `restart_count`)一直累加。后果不只是显示:on-failure 的重试上限是拿这个计数比的,用完上限的容器手动再启动后一次重试机会都没有。
- 做法:`driver.start` 成功后把两处计数清零(`_count_restarts_again`);启动失败不动。策略重启和探针重启不走 `start`,照旧累加。胶囊不走这条路径。
- 测试床 node-04(CRI 驱动)逐秒观察:`on-failure:2` 的容器重启两次后停下(计数 2);手动 start 后计数回到 0,又重启两次(1、2)后停下。


## CRI 驱动:等待策略重启的容器显示 Restarting(2026-12-31)

起因:openstack-test 和 portainer-test 在 zun-worker4 上都看到,两次自动重启之间容器显示 Stopped(docker 客户端里是 exited),有一瞬间还显示 Created;Docker 节点显示 Restarting。只看状态的用户或脚本会以为容器已经结束、不会再起。

原因:CRI 运行时只会说"已退出",驱动照写 Stopped;Docker 驱动的 Restarting 是 dockerd 自己报的。

做法(只改 `zun/container/cri/driver.py`):
- 运行时报已退出时,如果它是普通容器、记录上有退出码、且重启策略还会把它拉起来(`brings_back`),状态写 Restarting,否则仍写 Stopped。
- 所以这些情况仍是 Stopped:没有重启策略;主人自己停的;`on-failure` 正常退出(0)或重试次数用完;退出码读不到。
- 新的一次运行已创建但还没启动的那一瞬间,保持 Restarting,不显示 Created。
- 胶囊的成员容器不变(按 Kubernetes 的说法报,没有这个状态)。
- 接口规则:Restarting 的容器是已经退出的容器,Stopped 时允许的操作它都允许(带 stop 的删除、强制删除、reboot、commit、cp、update 等);两处例外:不带 force/stop 的删除返回 409(docker:先停止或强制删除);start 直接返回 202、什么都不做(docker 答"已经启动")。kill 当作不等待的 stop:此时没有进程可发信号,docker 的结果是容器停下、不再重启。
- 第一版(rev 240)只让它能 stop,结果 `docker rm -f` 一个不停崩溃的容器被 409 拒绝(portainer-test 当天发现),上面这条是修正(`zun/common/utils.py` 的 `validate_container_state`、`containers.py` 的 start;测试 `zun/tests/unit/common/test_between_two_runs_states.py`)。

测试:`zun/tests/unit/container/cri/test_between_two_runs.py`(10 项)。测试床(node-04 临时切 CRI 驱动):`on-failure:2` 依次显示 Running→Restarting→Running→Restarting→Running→Stopped;`always` 在等待时显示 Restarting,此时 stop 返回 202 并保持 Stopped,再 start 后计数回到 0。

## CRI 驱动:主人 start 时去掉"主人停的"标记;主人 kill 的容器不再被策略拉起(2026-12-31)

两处都是老缺陷,由 openstack-test 和 portainer-test 在 zun-worker4 上测 Restarting 时发现,和 Restarting 状态本身无关。

1. **start/restart 后很快退出的容器不再自动重启。** 主人 stop 时记录上打"主人停的"标记(`status_detail = 'stopped'`,restart 也是先 stop 再 start),这个标记原来要等下一次有人查到容器在运行时才去掉。容器 0–1 秒就退出时没人赶得上查到它在运行,标记还在,重启策略就当它是主人停的。做法:`driver.start` 成功后立刻去掉标记(和上一次运行留下的 `exit:<code>`),并读一次这次运行的开始时间(`_begins_a_run`)。
2. **`docker kill` 一个带重启策略的容器,它又被拉起来。** dockerd 的 kill 会让容器的下一次退出不再触发重启策略;CRI 运行时只报"已退出、137",驱动自己保存的重启策略就把它拉起来了,kill 等于没做,等容器停下的客户端一直等不到。做法:普通容器收到会结束进程的信号(KILL、TERM、INT、QUIT)后等它退出(最多 `KILLED_WITHIN`=10 秒),退出了就像主人 stop 那样记:Stopped、退出码、"主人停的"标记。信号被进程处理掉、没有退出的,不动。HUP 这类不结束进程的信号不等。胶囊成员只发信号,不变。`stop` 带信号时走内部的 `_signal`,不经过这段。

测试:`test_user_its_image_has_not.py` 的 `TestAStartOfTheOwners` 新增 3 项,`test_killed_by_its_owner.py` 6 项。测试床(node-04 临时切 CRI 驱动):`sleep 1; exit 3`+always,restart 或 stop 后 start 之后不查询 8 秒,修前停在 Stopped/'stopped',修后继续自动重启;`sleep 600`+always 被 kill -9 或 TERM 后 1 秒内 Stopped、退出码 137、35 秒内不再启动,之后 start 正常;HUP(被忽略)后仍 Running。

补充(同日,`kill` 赶上这次运行自己结束):信号发出时进程刚好自己退出,containerd 的 task 服务报"没有这个进程",`kill` 抛异常,没打"主人停的"标记,重启策略照常把容器拉起,网关等不到停下(portainer-test 在 rev 242 上 10 次里 1–2 次;zun-compute 日志有 `_InactiveRpcError` 堆栈)。dockerd 是先标记"手工停止"再发信号,所以那次退出同样是最后一次。做法:结束进程的信号发不出去、而容器已是 EXITED 时,同样记为主人停的(退出码是它自己的那个);容器还在运行而信号发不出去仍然报错;HUP 这类信号发不出去仍然报错。`test_killed_by_its_owner.py` 新增 3 项。

补充(同日,手动 start/restart 后重启等待间隔从头算):普通容器的重启等待(`_start_again_soon`,每次翻倍、最长 60 秒)记在 zun-compute 进程内存的 `_restart_waits` 里,主人 start 时没有清,修好依赖后手动重启的容器再失败一次要等一分钟(portainer-test:Docker 节点手动操作后间隔不变长)。做法:`driver.start` 成功后去掉这个容器的等待记录;策略自己的重启不经过 `start`,不受影响。⚠ 第一版改的是 `k8s_restart` 记录(那是胶囊成员用的),测试床实测无效后撤掉。测试床(node-04 临时切 CRI,`date +%s; exit 1`+always):修前初次间隔 1,4,6,8,12,20,36 秒,reboot 后下一次等 64 秒、stop+start 后 61 秒;修后 reboot 后 1,4,6,8,10,18,stop+start 后 2,4,6,6,10,18。

## CRI 驱动:stop 后的 start 要重新起虚拟机(用户 2026-12-31 定:保持现状,不做"停止后保留虚拟机")

CRI 路径上容器 stop 之后,它的 Kata 虚拟机一起收掉(卷插在虚拟机上,不收虚拟机卷放不开;见上文"容器停止就放开卷")。所以 stop 后的 start 要重新起虚拟机、接回网络和卷,生产 zun-worker4 实测 13–15 秒,和首次创建一个量级;restart 是在原虚拟机里换容器,约 2.5 秒。Docker 节点上 start 是 11–20 秒,restart 也要 13 秒以上。

没有做"停止后保留虚拟机一段时间再收"的原因:保留期内卷仍被占住(带卷的容器会退回 Compose/Portainer 重建时卷被占的问题,最多只能用于不带卷的容器);停止的容器继续占虚拟机内存;多出"已停止但虚拟机还在"的状态,要在删除、搬迁、主机重启、计量各条路径上处理。这是要写进用户差异说明的一条:要快就用 restart。

## Docker 驱动:一台主机的用量读数并发读、限时(2027-01-01)

`host_sample`(`GET /v1/hosts/{host}/stats`)原来向 dockerd 一个一个要 `stats(one_shot)`。正在被重启策略反复重启的容器,dockerd 一次要答 0.2–10 秒(常驻容器 5–16 毫秒),几个这样的容器就让整台主机超过 `[compute] stats_rpc_timeout`(10 秒),这台主机上所有容器这一轮都没有读数(Ceilometer 告警 `CeilometerZunHostReadStalled`)。做法:最多 16 个一起读,每个读数用自己的 docker 客户端;整轮最多等 `[docker] sample_deadline`(新配置,默认 5 秒,要小于 `stats_rpc_timeout`),到时还没答的容器这一轮记为"没有读数",其余照常返回。测试床 node-06(6 个 `sleep 5; exit 1`+always 加 1 个常驻):修前 8 次读取全部 10 秒超时 504;修后 8 次全部 200、约 5 秒,每次 4–6 个读数。测试 `test_sampling_a_host.py` 4 项。

顺带确认(没有改代码):Docker 节点上查询崩溃循环的容器慢(经 Zun 2–8 秒),慢在 dockerd 自己——它在(重新)启动 Kata 容器期间持有该容器的锁,inspect 被挡住(直接调 dockerd 的 inspect,45 秒里 6 次超过 1 秒,最长 9.6 秒)。⚠ 测试床 04/06 的 zun.conf 原来没写 `[docker] docker_remote_api_version`(默认 1.40,`one_shot` 要 1.41),所以测试床 Docker 节点一直读不到用量;已补成和生产一样的 1.44。

## placement 标记更新冲突不再记 ERROR(2027-01-01)

停用节点时更新 `CUSTOM_ZUN_COMPUTE_STATUS_DISABLED`,如果同一时刻有容器在占用或释放资源,placement 答 409(generation 变了),调用方会重读再试并成功;原来这一下记成 ERROR。现在 409 记 INFO,其它失败仍记 ERROR。

## 对照原生 Docker:Restarting 时 kill 的退出码(2027-01-01,没有改代码)

测试床上直接用 dockerd 建 `--restart always` 的 `sleep 1; exit 1`,在 restarting 时 `docker kill`:容器变 exited,退出码仍是 1,不是 137。所以 CRI 驱动现在"保留上一次退出码"的行为和原生 Docker 一致;之前计划的"补成 137"取消。

## 运行中的容器也记录上一次结束时间 `finished_at`(2027-01-01)

原生 dockerd 实测:容器被重启策略拉起后(restarting 和之后的 running),以及主人手动 restart 之后,`FinishedAt` 都保留上一次的结束时间;只有第一次运行期间是零值。

- **Docker 驱动**:原来只在查询正好碰到 restarting 或已停止时才读 `FinishedAt`,所以没人在那一刻查询就一直是空或旧值,手动 restart 后也不更新(portainer-test 在 tk-001-002 上按 9 秒间隔查询 23 次里 10 次不对)。现在运行中也读,按秒比较,相同不重写。测试床 node-06:修前手动 restart 后和崩溃循环(20 秒查一次)全是空;修后每次都是上一次结束时间。
- **CRI 驱动**:原来根本不往容器记录写 `finished_at`(已停止的容器网关用记录最后修改时间顶替)。现在记录退出码的两处(自己退出、主人 stop/kill)同时写入运行时报告的结束时间。测试床 node-04 临时切 CRI 实测:手动 restart 后、崩溃循环的 running 和 restarting 都正确。

测试:`test_runtime_facts.py` +2,新 `test_when_a_run_ended.py` 3 项。

## 挂卷失败原因:认得 `volume_update_pending`(2027-01-01)

Kata(fivetime/kata-containers #5,未合并)在"上一次挂盘超时、虚拟机还没答复"时对同一块盘再挂会报 `failed to create device: volume_update_pending: the hypervisor has not settled the last attach of <path>`。租户看到的失败原因归到已有的"卷没能进到容器里,可以再试"(`VOLUME_NOT_GIVEN`),不带路径。Zun 不按报错文字解除映射,这条只影响显示。

## 断不开的卷保留记录、周期重试(2027-01-01,带数据库迁移 `a3d7c9e1f5b2`)

**问题(测试床复现)**:强制删除容器时卷的设备还被占着(虚拟机进程刚结束、磁盘还没放开——Nova-Kata-Driver 实测 Cloud Hypervisor 和 Dragonball 在进程消失后约一分钟 `rbd unmap` 仍报 busy),断开失败。强制删除会继续往下走,原来的代码把卷记录一起删掉:

- 为容器创建的卷:接着去删一个仍"使用中"的 Cinder 卷,被拒;`CinderWorkflow.delete_volume` 的 `except cinder_exception`(捕获的是模块不是异常)自己抛 TypeError,删除半途中止,容器停在 Deleting。
- 无论哪种:卷在 Cinder 里仍"使用中"、设备仍映射在宿主机上、Zun 里已没有任何记录,要人去找、去清。

**改法**:

- `_detach_volume`:断开失败而调用方不要求抛错(强制删除、运行时自己删掉容器后的释放)时,**不删卷记录**,也不去删这块卷。
- 迁移 `a3d7c9e1f5b2`:去掉 `volume_mapping.container_uuid` 到 `container.uuid` 的外键——有这条外键,卷记录在就删不掉容器记录(测试床实测 1451)。只删约束,列和索引不动,旧代码照常工作。
- 新周期任务 `let_go_of_volumes_left`(间隔同 `reclaim_node_resources_interval`,默认 600 秒):找"本机挂的、有连接信息、容器记录已不存在"的卷记录,重试断开(从不强制);成功后删记录,为容器创建的卷一并删除。别的主机挂的、容器还在的、从没挂上的都不碰。
- `CinderWorkflow.delete_volume` 的 except 改成捕获真正的异常。

**测试床 node-06(间隔临时调到 30 秒)**:卷设备用一个进程占住,强制删除容器——修前容器停在 Deleting、放开占用后卷仍"使用中"且仍映射(手工清理);修后容器 35 秒删掉,占用期间卷"使用中"、记录保留、日志每轮一条 WARNING,放开后下一轮自动断开、解除映射、删除卷。单测 `test_a_volume_that_could_not_be_let_go.py` 9 项(真实数据库行),`test_cinder_workflow.py` +1。⚠ 单测用 SQLite 不检查外键,外键问题是测试床上才发现的。

## 单个容器显示它的挂载(接口 1.91,2027-01-01)

**问题(portainer-test、openstack-test 都提到)**:按大小自动创建的卷(docker 的匿名卷 `-v /data`)在项目的卷列表里,但没有任何地方说它属于哪个容器、挂在哪个路径——Cinder 的 attachment 只记容器和设备路径。DaaS 网关因此在 `docker inspect` 的 Mounts 里把名字留空;原生 dockerd 会显示名字,且与 `docker volume ls` 一致。

**改法**:`GET /v1/containers/{id}` 多一个 `mounts`,每块卷一项:`type`(卷的提供者)、`source`(卷的 id)、`destination`(容器里的路径)、`read_only`、`auto_remove`(是否为这个容器创建、随它删除)。写进容器的文件也存成映射但不是卷,不列出。容器列表不带这个字段(每个容器多一次查询)。和 fork 其它字段一样,任何版本都给。

只读数据库,不动 zun-compute,没有迁移。单测 `zun/tests/unit/api/test_mounts_shown.py` 6 项。测试床:经网关创建带两块匿名卷的容器,inspect 里各显示自己的卷 id,与卷列表一致;只创建没启动时也有。

## 容器列表带挂载、匿名卷随新容器交接(接口 1.92,2027-01-01)

**问题**:compose 更新服务时,从**容器列表**的 Mounts 读旧容器的卷名(Type=volume 用 Name),把同一块卷挂给新容器(`pkg/compose/create.go` 的 `buildContainerMountOptions`),顺序是建新→停旧→删旧→改名→启动新。这里列表不带卷名,而且为容器创建的卷随旧容器删除,所以更新后匿名卷是空的(12-12 生产实测;当时的处理是创建时警告)。

**改法**:

- `GET /v1/containers` 也带 `mounts`(1.91 只给单个容器),整页一次查询(`list_volume_mappings_of`);按 `fields` 取的列表不带。
- 交接:创建容器时以 `source` 指名一块"当前有 auto_remove 映射"的卷(即 Zun 为别的容器按大小创建的),新容器的卷记录也标 auto_remove。删除一侧没有改——本来就是"auto_remove 且是这块卷的最后一条映射才删卷",所以旧容器删除时卷留下,之后随新容器删除。卷始终有主人,不会留下没人知道的计费卷。
- 租户自己的卷(auto_remove=False)被指名使用不受影响;胶囊创建走 `capsules.py`,没有动。

单测 `zun/tests/unit/api/test_mounts_shown.py` 共 17 项。测试床(真实 compose 2.40.3 经网关):连续更新服务两次,同一块匿名卷跟着新容器、数据都在;`down` 后卷和容器清空;新容器建了没启动就删,卷仍归旧容器,旧容器删除后卷删除;`up -V` 换新卷、旧卷删除。

**1.92 上线当天的修复**:列表和"是否为容器创建的卷"最初是先查映射、再逐条读各自的卷记录(`VolumeMapping` 对象读 `cinder_volume_id`/`auto_remove` 时各自再查一次 `Volume`)。同项目里别的容器和它的卷正好在两次查询之间被删,整次列表就报 `Volume <id> could not be found`(生产 16:05 UTC,compose 更新时列容器失败一次,重试即好);而且每条映射多一次查询,并不是"一次查询"。改为一条联表查询直接取列(`list_volume_mappings_of` 返回行,`is_volume_made_for_a_container`),不再经过对象。单测用"读单条卷记录就报错"复现。

## 启动失败的容器保留它的卷(2027-01-01)

**问题(上游就有)**:`_do_container_start` 失败时走 `_fail_container`,和创建失败同一段:断开容器的全部卷、去掉挂载记录,为容器创建的卷(auto_remove)连数据一起删。测试床实测:运行过、写过数据的容器停止后再启动失败一次,匿名卷被删、具名卷从容器上摘掉(Zun 的 mounts 变空),之后即使启动成功也一块卷都没有;首次启动失败同样。主机恢复后自动拉起容器(to_be_tried_again)失败也走这段。原生 Docker 把容器的卷保留到容器被删除。

**改法**:`_fail_container(..., keeps_volumes=True)`——启动失败时不断开、不删记录;容器删除时照常清理。自动删除的容器(`--rm`)启动失败后记录直接回收,没有后续清理机会,所以仍然当场放开卷。创建失败、重建失败的路径没动。

单测 `zun/tests/unit/compute/test_a_start_that_failed_keeps_the_volumes.py`(先在旧代码上失败)。测试床(Docker 驱动,真实 docker 客户端经网关):具名卷+匿名卷的容器首次启动失败→两块卷都在;修复后启动→写入;停止后再次启动失败→两块卷都在;再修复启动→两块卷里前后两次写入的数据都在;删除容器后匿名卷删除、具名卷保留;`--rm` 启动失败不留容器和卷。

**上线当天的两处补充(rev 250 之后)**:

- **启动失败的容器放开卷的设备、保留记录**。rev 250 把卷连设备一起留在启动失败的容器上,结果这块具名卷别的容器一直挂不上(生产:用户不存在的容器占着卷,4 分钟后仍是"still attached to another container";Portainer 的 Recreate 先启动新容器,报的是"卷被占用"而不是真正的原因)。停止的容器本来就会放开设备、下次启动再挂(`_release_volumes_of_stopped`),启动失败的容器状态不是 Stopped 所以没走到。现在 `_fail_container(keeps_volumes=True)` 之后按同一套放开(`not_started=True`):记录留着(卷仍是它的、匿名卷不删),设备放开,下次启动再挂上。
- **CRI:没启动起来的替身容器不留在沙箱里**。`_restart_exited` 先建新容器再启动,启动失败时只把记录指回旧容器,新容器留在沙箱里占着"名字+第 N 次"——第三次启动起 CreateContainer 报 `failed to reserve container name`,租户看到的是没有原因的"The container could not be started"(生产 zun-worker4,测试床三次启动复现)。现在启动失败就删掉这个替身(旧容器写过的内容都在,层是复制不是移动),并按 docker 的约定写退出码:命令不存在 127、无权执行 126(原来停在上一次运行的退出码,看起来像正常结束)。

测试床:①启动失败的容器 A(用户不存在)带具名卷,另一个容器 B 挂同一块卷 14–15 秒启动成功(两组),A 的详情里两块卷仍在;②运行过的容器再次启动失败后,别的容器能读到具名卷里的数据,匿名卷修好再启动后两次写入都在;③CRI 节点连续四次启动失败,每次都给出"命令不存在"、退出码 127,沙箱里只剩一个旧容器,日志无 reserve 报错。**原有限制(未改)**:`docker cp` 进"停止的、带具名卷的容器"报 `Could not find the file /`(正常停止的也一样)。

**rev 251 复测后的三处(API 1.93)**:

- **为容器创建的卷也等到启动时再挂(1.93)**。按 `size` 新建的卷(docker 的匿名卷)原来在创建容器时就挂上,之后一直占着:容器停止或启动失败后,别的容器按名字挂这块卷被拒("still in use")。Portainer 编辑页重新部署会把匿名卷按名字传给新容器,顺序是"停旧→启动新→删旧",于是新容器启动失败,旧容器也停在 exited(生产,portainer-test)。`attach_at_start` 原来只能用于 `source` 给出的卷,现在也可用于 `size` 新建的卷:启动时挂、停止或启动失败后放开(记录仍在,随最后一个持有它的容器删除)。调用方选用,不带这个字段的行为不变;网关在后端 ≥1.93 时对匿名卷带上它。
- **docker cp 进停止的带卷容器**。dockerd 拷贝前要挂上容器的全部绑定源;卷放开后节点上代表它的那个目录也没了,任何路径的拷贝都报 `Could not find the file /`。现在拷贝前把等待启动的卷的占位目录(封住的空目录,与"创建后未启动"时相同)补回来。拷到卷上的路径仍按原样拒绝。
- **`--rm` 的容器启动被拒(卷被别的容器占着)时删除它**。原来容器留在 Created,`docker run --rm` 的客户端等它消失,一直等下去。API 处的拒绝和节点上挂卷超时两处都按 docker 的做法删掉。

测试床(真实 docker/compose):停止的 A 和启动失败的 A,B 同时挂它的匿名卷和具名卷都能启动并读到数据(Docker 节点 19 秒、CRI 节点 17 秒),删掉 A 后卷随 B,B 删除后匿名卷删除;A 再启动数据都在;停止的带卷容器 cp 进出正常、拷到卷上仍被拒;`run --rm` 遇卷被占 8–17 秒报错返回、不留容器;compose 连续两次更新匿名卷不变、down 不留残留。

**CRI:换了新沙箱的容器启动失败也当场写退出码(rev 252 复测)**。容器停止后它的沙箱(虚拟机)也停掉,再启动时建新沙箱、新容器——这个容器不是"已退出的",启动失败不经过 `_restart_exited`,没人写退出码,显示的是上一次运行的值(正常结束的 0、被停止的 137)。f4d327b2 只修了"沙箱还在、容器已退出"那条路径;生产上同样条件的两个容器一个 127 一个 0,区别只是前者有一次失败走了已修的路径。现在两条路径都经 `_says_how_it_was_not_run` 写退出码和 `status_detail`(命令不存在 127、无权执行 126)。测试床(CRI):运行→停止→启动失败,旧代码两次都停在 137,修复后两次都是 127。

**kill 结束的容器当场放开卷(rev 252 复测)**。stop 在停止流程里当场放开卷;kill 只发信号,容器算"自己退出",卷要等节点下一次周期检查(约 60 秒一轮)发现它停了才放开,这期间别的容器挂同一块卷报 still attached(生产 Docker 节点 5 次:3.6–60.2 秒;测试床最长 67 秒)。现在 `_do_container_kill` 在驱动说容器已被这次 kill 结束(状态 Stopped)时,和 stop 一样调 `_release_volumes_of_stopped`;还在运行的(信号被进程自己处理)不动,重启策略可能把它带回来的不放(与自己退出的规则相同)。测试床真实 docker 客户端:Docker 驱动 5 次(4 次 KILL、1 次 TERM)、CRI 驱动 2 次,另一个容器都是第一次就挂上并读到数据(14–19 秒,即一次启动的时间),被 kill 的容器之后再启动数据都在。

**查单个容器不再为不应答的主机等一分钟(`[compute] show_rpc_timeout`,默认 10 秒)**。`GET /v1/containers/<id>` 向容器所在主机发同步 RPC `container_show`;主机只有在服务已被判为 down 时才跳过。主机崩溃到判 down 之间(service_down_time,生产 180 秒),这次 RPC 等满 rpc_response_timeout(默认 60 秒)后请求报 504,而只读数据库的列表立刻回答(masakari-dev 2027-01-02 的 zun-worker5 崩溃演练中发现)。现在这次 RPC 有自己的期限,超时抛 `ContainerHostDidNotAnswer`(`ContainerHostNotUp` 的子类),控制器原有的处理就用数据库记录回答。测试床(暂停 node-04 的 zun-compute 进程):旧代码 60.06 秒后 504;修复后 10.1 秒返回 200、状态取自记录,经网关 `docker inspect` 10.3 秒;主机恢复后 0.09 秒。

**带重启策略的容器被 kill 后也当场放开卷(rev 254 复测)**。512c5a18 里 kill 之后放卷有一个限制:重启策略可能把容器带回来的不放。这个限制保护的是不会发生的情况——dockerd 的 kill(KILL 或容器的停止信号)调 `ExitOnNext` 并记 `HasBeenManuallyStopped`,重启策略不再把它带回来(moby `daemon/kill.go`);CRI 驱动把被 kill 的容器记为主人停止,本来就放;stop 在两种驱动上都不看重启策略。只有 Docker 驱动上被 kill 的 `always` 容器一直占着卷到被删除(生产:75 秒内别的容器都挂不上)。现在驱动说容器已被这次 kill 结束就放,和 stop 一样。测试床(Docker 驱动,真实客户端):always、unless-stopped、on-failure:3 各一次,别的容器第一次就挂上并读到数据,55 秒后被 kill 的容器仍是 exited、RestartCount 0,之后再启动数据都在;被 kill 的 always 容器在两台 zun-compute 重启后仍是 exited,借走卷的容器照常运行(测试床 dockerd 带 --restart=false,由 Zun 按记录的状态拉起容器;记录为 Stopped 的不拉)。没有测的:由 dockerd 自己按策略拉起容器的部署(不带 --restart=false)里 dockerd 重启会把手动停止的 always 容器带回来,那时卷没有挂——stop 之后的容器在这种部署里早就如此,这次没有改变它。

同一提交:查单个容器用记录回答时的日志从 ERROR 降为 WARNING(rev 255 之后 Docker 节点上反复重启的容器每次被查看都会打一条)。

**Docker 驱动:被 TERM/INT/QUIT 结束的容器也算被这次 kill 结束(rev 256 复测)**。Docker 驱动的 kill 只把 KILL 当作"结束容器"的信号;`docker kill -s TERM` 只发信号就返回,容器随后退出被当成自己退出,带重启策略的就一直不放卷(生产 Docker 节点:openstack-test 14/14、portainer-test 8/8,等 150 秒仍被占;不带策略的约 6 秒后由周期检查放开;CRI 驱动一直是对的——它发完信号等 10 秒看容器是否退出)。现在 Docker 驱动对 TERM、INT、QUIT(名字、带 SIG 前缀、数字三种写法)也等最多 10 秒(`KILLED_WITHIN`):dockerd 说容器已退出且不是 restarting,就记为 Stopped,由 `_do_container_kill` 当场放卷;dockerd 说 restarting(它的停止信号是别的,重启没被取消)或 10 秒内还在运行,就不动。依据:dockerd 在容器退出时持锁决定是否重启,要重启的从那一刻起就是 restarting,不会只是 exited(moby `daemon/monitor.go` handleContainerExit)。测试床(真实客户端,进程 trap TERM 后 exit 7):旧代码 always、on-failure:3 各试 6 次约 55 秒都被拒;修复后 always、on-failure:3、unless-stopped、无策略、always+`--stop-signal QUIT` 五种都是第一次就挂上并读到数据,被 kill 的容器 25 秒后仍 exited、RestartCount 0,再启动数据都在。没有在测试床实测到的:dockerd 真的把容器重启的那条分支(只有单测)、10 秒内没退出的容器(仍按自己退出处理,带策略的不放卷)。

**Docker 驱动:带重启策略、dockerd 不会再拉起的容器也放卷(`DockerDriver.brings_back`,rev 256 复测后 openstack-test 指出)**。原来 Docker 驱动上只看"有没有重启策略":有就认为 dockerd 会把它带回来,卷一直占着(2026-12-21 起有意如此,见上文"带重启策略的容器自己退出不放卷")。这把三种已经停住、不会再起来的容器也算了进去:`on-failure` 正常退出(退出码 0)、`on-failure:N` 重试用完、收到 TERM 后超过 10 秒才退出的;它们已是 Stopped,再 stop 到不了节点,用户只能 rm 或先 start 再 stop。现在问 dockerd:它在容器退出时持锁决定是否重启,要重启的从那一刻起就是 restarting(moby `daemon/monitor.go` handleContainerExit),所以带策略而只是 exited 的就是不会再被带回来的——放卷;running、restarting、或问不到 dockerd 的——不放。CRI 驱动 2026-12-24 起已是同样的规则(`CriDriver.brings_back`)。测试床(真实客户端,另一个容器挂同一块卷):`on-failure` 正常退出——旧代码 124 秒 9 次都被拒,修复后第一次成功;`on-failure:2` 重试用完(RestartCount 2)——第一次成功;`always` 收到 TERM 15 秒后才退出——43 秒第 3 次成功(等周期检查);`always` 不断崩溃(重启 12 次)——121 秒 9 次都被拒,符合预期。zun-compute 启动时会把本机已停止的容器都看一遍,所以上线时已有的这类容器也会放卷。不变的:dockerd 自己重启会把 `always` 容器带回来的部署(不带 --restart=false),与 stop 之后的容器一样。

**CRI 驱动:收到 TERM 后超过 10 秒才退出的容器,不再被重启策略拉起(rev 257 复测,openstack-test,zun-worker4 2/2)**。CRI 驱动的 kill 发完 TERM/INT/QUIT 只等 10 秒(`KILLED_WITHIN`);10 秒后才退出的被当成自己退出,`always`/`unless-stopped` 的就被驱动自己保存的重启策略重新拉起,卷也一直占着。dockerd 不是这样:发信号时就告诉监视器"下一次退出是最后一次",不管进程多久才听话(Docker 节点 2/2 保持 exited)。现在 10 秒内没退出的普通容器记一个标记 `status_detail='ending'`(`ENDS_WITH_ITS_NEXT_EXIT`,容器仍是 Running);之后同步发现它退出,就改记为主人停的(`stopped`),不重启、放卷;再次 start 时标记清掉,策略恢复。胶囊成员不走这条路径(kill 对它只发信号),kubezun 读到的 status_detail 不变。与 Docker 一致的一点副作用:进程自己处理了 TERM 没退出,很久以后才自己退出,那一次也不会被重启。测试床 node-04(CRI,真实客户端,进程 trap TERM 后 sleep 再 exit 0):旧驱动 always+20 秒——25 秒时变回 running、RestartCount 1,另一个容器 4 次都挂不上卷;修复后 always+20 秒、unless-stopped+12 秒都保持 exited、RestartCount 0,另一个容器第一次就挂上;`stop -t 40` 原本就正常;慢退出后再 start,容器自己退出仍被重启(RestartCount 1)。

