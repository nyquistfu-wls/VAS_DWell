# VAS_DWell_Update.md

> **已封存**：本文件是逐次追加的原始需求筆記，內容已全部實作完成並整合進
> [../VAS_DWell.md](../VAS_DWell.md)。僅保留作歷史參考，不再更新；之後新的需求變更請直接寫進
> `../VAS_DWell.md` 的待辦章節，不要再開新的 Update 檔案。

## 發生警報會記錄在 /log/Alarm_log_{date_{time}}.log, 不會覆寫, LOG 每日更新
- 報警時會存入 照片 /SnapShot/Alarm_IP_{date}_{time}.jpg
- 在 modbus tcp server set "1" , 1秒後 reset "0" , 攝影機編號 對映 address, 如 camera 1 =: address 1

## 監看牆
- 修改串流影像為 "640x480" , 以子碼流不修改尺寸為主, 多邊形比例要能維持
- 可下拉選定顯示方式 "2x2" ,"3x3", "4X4", "5X5", "6X6"