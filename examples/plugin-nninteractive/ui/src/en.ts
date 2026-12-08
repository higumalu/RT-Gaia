/**
 * 面板與工具的英文（`@rtgaia/sdk` 的 `registerMessages`）：key 是原文（繁中），宿主依介面語言用 `t()` 取。
 * manifest 的 `description` 也在這裡 —— 宿主的 Plugins 選單與管理頁經 `t()` 顯示。
 */
export const EN: Readonly<Record<string, string>> = {
  // manifest（plugin.py 的 MANIFEST）
  '互動式 3D 分割：在 ROI 編輯裡用點、框、塗抹、套索，結果直接寫進目前選的結構（可復原）。模型 nnInteractive（MIC-DKFZ），權重 CC BY-NC-SA 4.0（非商業）。':
    'Interactive 3D segmentation: points, boxes, scribbles and lasso; the result goes straight into the selected structure (undoable). Model nnInteractive (MIC-DKFZ), weights CC BY-NC-SA 4.0 (non-commercial).',
  // 面板
  要畫的結構: 'Structure to draw',
  '（選一個結構）': '(choose a structure)',
  新結構的名稱: 'Name of a new structure',
  新增: 'Add',
  '這個結構不能改；換一個或新增一個': 'This structure cannot be edited; choose another or add one',
  提示: 'Prompt',
  點: 'Point',
  框: 'Box',
  套索: 'Lasso',
  塗抹: 'Scribble',
  '點一下目標（或要排除的地方）': 'Click the target (or the place to exclude)',
  在一個切面上拖出目標的外框: "Drag the target's outline box on one slice",
  在一個切面上圈出目標: 'Circle the target on one slice',
  在一個切面上畫過目標: 'Draw across the target on one slice',
  加入: 'Include',
  排除: 'Exclude',
  '；按住 Shift 反過來（加入↔排除）': '; hold Shift for the opposite (include ↔ exclude)',
  '使用 nnInteractive 工具': 'Use the nnInteractive tool',
  '還沒開始：第一次用工具時載入模型（約數秒），用完或閒置 10 分鐘就釋放 GPU':
    'Not started: the model loads the first time you use the tool (a few seconds) and frees the GPU when you finish or after 10 idle minutes',
  '載入影像與模型…': 'Loading the image and the model…',
  '載入中：{phase}': 'Loading: {phase}',
  載入影像: 'loading the image',
  影像取樣到結構的網格: 'resampling the image onto the structure grid',
  載入模型: 'loading the model',
  就緒: 'ready',
  '計算中…': 'Computing…',
  '就緒（{device}）': 'Ready ({device})',
  ' · 上一次 {ms} ms': ' · last {ms} ms',
  這次沒有改變: 'nothing changed',
  重新開始: 'Start over',
  '丟掉之前的提示，從結構現在的樣子重新開始': 'Forget the previous prompts and start over from the structure as it is now',
  下一個提示會從結構現在的樣子重新開始: 'The next prompt starts over from the structure as it is now',
  結束: 'Finish',
  '結束這次互動並釋放 GPU': 'End this session and free the GPU',
  '結果直接寫進選的結構，跟筆刷的編輯一樣：可以復原（Ctrl＋Z）、照常存檔、要經過簽核。':
    'Results go straight into the selected structure and behave like brush edits: they can be undone (Ctrl+Z), are saved as usual, and need sign-off.',
  '模型：nnInteractive（MIC-DKFZ），權重授權 CC BY-NC-SA 4.0，僅限非商業用途。':
    'Model: nnInteractive (MIC-DKFZ); weights licensed CC BY-NC-SA 4.0, non-commercial use only.',
  // 工具的提示
  '先在 nnInteractive 面板（或 ROI 清單）選一個要畫的結構': 'First choose a structure to draw in the nnInteractive panel (or the ROI list)',
  '這個結構不能改（匯入的、已核准的或別人的）；換一個或建一個新的':
    'This structure cannot be edited (imported, approved or another user’s); choose another or create one',
  找不到這個結構的圖層: 'The layer of this structure is missing',
  'nnInteractive 還不支援 4D 的結構': 'nnInteractive does not support 4D structures yet',
  '這個結構的座標系（FoR）裡沒有影像': "There is no image in this structure's frame of reference",
  點在影像外面: 'The point is outside the image',
  '框、套索、塗抹只能畫在跟影像軸對齊的切面上（軸向、冠狀、矢狀）；斜切面請用點':
    'Boxes, lassos and scribbles work only on slices aligned with the image axes (axial, coronal, sagittal); use points on oblique slices',
  框在影像外面: 'The box is outside the image',
  套索太小或在影像外面: 'The lasso is too small or outside the image',
  塗抹在影像外面: 'The scribble is outside the image',
  '等太久了：模型沒有載入': 'Timed out: the model did not load',
  'session 沒有開起來': 'The session did not start',
  '結果寫不進結構（不在網格裡？）': 'The result could not be written into the structure (outside the grid?)',
  'nnInteractive：{error}': 'nnInteractive: {error}',
  '畫面上沒有可以用的格子': 'No usable viewport on screen',
  '要指定結構（structure_id）': 'Specify the structure (structure_id)',
  '{what} 要是三個數字（病人座標 mm）': '{what} must be three numbers (patient coordinates, mm)',
  '框要有兩個角': 'A box needs two corners',
  'nnInteractive：點': 'nnInteractive: point',
  'nnInteractive：框': 'nnInteractive: box',
  'nnInteractive：套索': 'nnInteractive: lasso',
  'nnInteractive：塗抹': 'nnInteractive: scribble',
  '套索至少要三個點、塗抹至少要兩個點': 'A lasso needs at least three points, a scribble at least two',
  'nnInteractive：結束': 'nnInteractive: finish',
};
