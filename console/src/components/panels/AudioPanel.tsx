import { useEffect, useState } from 'react';
import { api, type AudioBinding, type AudioPins } from '../../services/api';
import { useDeviceStore } from '../../stores/deviceStore';
import { LiveAudio } from './LiveAudio';
import { WakeRecording } from './WakeRecording';

const fields = [
  ['rx_bclk', '麦克风 SCK'], ['rx_ws', '麦克风 WS'], ['rx_data', '麦克风 SD'],
  ['tx_bclk', '扬声器 BCLK'], ['tx_ws', '扬声器 LRCLK'], ['tx_data', '扬声器 DIN'],
] as const;
const button = 'rounded bg-blue-700 px-2 py-1 text-white disabled:opacity-50';

export function AudioPanel({ requestCommand }: { requestCommand: (op: string, params: Record<string, unknown>) => Promise<unknown> }) {
  const connected = useDeviceStore((state) => state.connected);
  const [pins, setPins] = useState<AudioPins>({ rx_bclk: 0, rx_ws: 1, rx_data: 7, tx_bclk: 11, tx_ws: 2, tx_data: 10 });
  const binding = useDeviceStore((state) => state.audioBinding);
  const [slot, setSlot] = useState<AudioBinding['rx_slot']>('left');
  const [boundSlot, setBoundSlot] = useState<AudioBinding['rx_slot']>('left');
  const setBinding = useDeviceStore((state) => state.setAudioBinding);
  const wakeLog = useDeviceStore((state) => state.wakeLog);
  const clearWakeLog = useDeviceStore((state) => state.clearWakeLog);
  const [wakeActive, setWakeActive] = useState(false);
  const [liveActive, setLiveActive] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [seconds, setSeconds] = useState(3);
  const [recording, setRecording] = useState<Blob | null>(null);
  const [url, setUrl] = useState('');

  useEffect(() => {
    let active = true;
    api.getAudioBinding().then(({ pins, rx_slot }) => {
      if (!active) return;
      setBinding(pins);
      if (pins) setPins(pins);
      setSlot(rx_slot ?? 'left');
      setBoundSlot(rx_slot ?? 'left');
    }).catch((error: Error) => { if (active) setMessage(error.message); });
    return () => { active = false; };
  }, [setBinding]);

  useEffect(() => {
    if (!recording) return;
    const next = URL.createObjectURL(recording);
    setUrl(next);
    return () => URL.revokeObjectURL(next);
  }, [recording]);

  const run = async (action: () => Promise<void>, status: string) => {
    setBusy(true);
    setMessage(status);
    try {
      await action();
    } catch (error) {
      setMessage(error instanceof Error ? error.message : String(error));
    } finally {
      setBusy(false);
    }
  };
  const disabled = !connected || busy || liveActive;
  const ready = binding !== null && slot === boundSlot && fields.every(([key]) => pins[key] === binding[key]);

  return (
    <div className="overflow-y-auto p-3 space-y-4 text-xs">
      <form className="space-y-2" onSubmit={(event) => {
        event.preventDefault();
        void run(async () => {
          const result = await requestCommand('audio_bind', { ...pins, rx_slot: slot }) as AudioBinding;
          setBinding(result.pins);
          setBoundSlot(result.rx_slot);
          setMessage('I²S 引脚已绑定');
        }, '正在绑定…');
      }}>
        <div className="grid grid-cols-2 gap-2">
          {fields.map(([key, label]) => (
            <label key={key} className="flex items-center justify-between gap-1">
              {label}
              <input type="number" min={0} max={23} required disabled={busy}
                value={Number.isNaN(pins[key]) ? '' : pins[key]}
                className="w-14 rounded bg-gray-800 px-1 py-1"
                onChange={(event) => setPins({ ...pins, [key]: event.target.valueAsNumber })} />
            </label>
          ))}
        </div>
        <label className="flex items-center justify-between">
          麦克风声道
          <select className="rounded bg-gray-800 px-2 py-1" value={slot} disabled={busy || liveActive || wakeActive}
            onChange={(event) => setSlot(event.target.value === 'right' ? 'right' : 'left')}>
            <option value="left">左声道</option>
            <option value="right">右声道</option>
          </select>
        </label>
        <div className="flex gap-2">
          <button className={button} disabled={disabled || wakeActive}>{binding ? '更新绑定' : '绑定引脚'}</button>
          <button type="button" className={button} disabled={disabled || !binding || wakeActive} onClick={() => void run(async () => {
            const result = await requestCommand('audio_unbind', {}) as AudioBinding;
            setBinding(result.pins);
            setMessage('I²S 绑定已解除');
          }, '正在解绑…')}>解除绑定</button>
        </div>
      </form>
      <button className={button} disabled={disabled || !ready || wakeActive} onClick={() => void run(async () => {
        await api.audioTestTone();
        setMessage('板子已接受播放指令');
      }, '正在测试扬声器…')}>播放测试音</button>
      <form className="flex items-center gap-2" onSubmit={(event) => {
        event.preventDefault();
        void run(async () => {
          setRecording(await api.recordAudio(seconds));
          setMessage('录音完成，可在本机播放');
        }, '正在从 ESP32 麦克风录音…');
      }}>
        <label className="flex items-center gap-1">录音秒数
          <input className="w-12 rounded bg-gray-800 p-1" type="number" min={1} max={10} required
            disabled={busy} value={Number.isNaN(seconds) ? '' : seconds} onChange={(event) => setSeconds(event.target.valueAsNumber)} />
        </label>
        <button className={button} disabled={disabled || !ready || wakeActive}>开始录音</button>
      </form>
      {message && <p role="status">{message}</p>}
      {url && <audio className="w-full" aria-label="本机回放录音" controls src={url} />}
      <LiveAudio disabled={disabled || !ready || wakeActive} onActive={setLiveActive} />
      <section className="space-y-2 border-t border-gray-700 pt-3" aria-label="唤醒词测试">
        <h3 className="font-semibold">唤醒词测试</h3>
        <WakeRecording disabled={disabled || !ready} onActive={setWakeActive} />
        <div className="flex items-center justify-between text-gray-400">
          <span>识别日志</span>
          <button disabled={!wakeLog.length} className="disabled:opacity-50" onClick={clearWakeLog}>清空</button>
        </div>
        <div role="log" aria-label="唤醒词识别日志" className="max-h-40 space-y-1 overflow-y-auto rounded bg-gray-950 p-2 font-mono">
          {wakeLog.length === 0 ? <p className="text-gray-500">暂无识别记录</p> : wakeLog.map(({ phrase, timestamp, recordingSeconds }, index) => (
            <p key={`${timestamp}-${index}`}><time>[{new Date(timestamp * 1000).toLocaleTimeString()}]</time> 识别到 {phrase}
              {recordingSeconds != null && ` · 录音 ${recordingSeconds.toFixed(2)} 秒`}</p>
          ))}
        </div>
      </section>
    </div>
  );
}
