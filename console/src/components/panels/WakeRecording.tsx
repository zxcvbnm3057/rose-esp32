import { useEffect, useRef, useState } from 'react';
import { useDeviceStore } from '../../stores/deviceStore';

function wav(frames: ArrayBuffer[]): Blob {
  const size = frames.reduce((sum, frame) => sum + frame.byteLength, 0);
  const header = new DataView(new ArrayBuffer(44));
  for (const [offset, tag] of [[0, 'RIFF'], [8, 'WAVE'], [12, 'fmt '], [36, 'data']] as const) {
    for (let i = 0; i < tag.length; i++) header.setUint8(offset + i, tag.charCodeAt(i));
  }
  header.setUint32(4, size + 36, true);
  header.setUint32(16, 16, true);
  header.setUint16(20, 1, true);
  header.setUint16(22, 1, true);
  header.setUint32(24, 16000, true);
  header.setUint32(28, 32000, true);
  header.setUint16(32, 2, true);
  header.setUint16(34, 16, true);
  header.setUint32(40, size, true);
  return new Blob([header.buffer, ...frames], { type: 'audio/wav' });
}

export function WakeRecording({ disabled, onActive }: { disabled: boolean; onActive: (active: boolean) => void }) {
  const socket = useRef<WebSocket | null>(null);
  const urls = useRef<string[]>([]);
  const addLog = useDeviceStore((state) => state.addWakeLog);
  const [active, setActive] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [status, setStatus] = useState('');
  const [clips, setClips] = useState<{ label: string; url: string }[]>([]);
  useEffect(() => () => {
    const ws = socket.current;
    if (ws) {
      ws.onmessage = ws.onclose = null;
      ws.close();
    }
    onActive(false);
    urls.current.forEach((url) => URL.revokeObjectURL(url));
  }, [onActive]);

  const start = () => {
    if (socket.current) return;
    const url = new URL('/api/v1/audio/wake-record', location.href);
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(url);
    socket.current = ws;
    ws.binaryType = 'arraybuffer';
    setActive(true);
    onActive(true);
    setStatus('正在启动监听和录音…');
    let frames: ArrayBuffer[] = [];
    let count = 0;
    let peak = 0;
    let error = '';
    let detections = 0;
    const finish = (label: string) => {
      if (!frames.length) return;
      const url = URL.createObjectURL(wav(frames));
      frames = [];
      urls.current.push(url);
      setClips((items) => [...items, { label, url }]);
    };
    ws.onmessage = ({ data }) => {
      if (data instanceof ArrayBuffer) {
        frames.push(data);
        count++;
        for (const sample of new Int16Array(data)) peak = Math.max(peak, Math.abs(sample));
        if (count % 100 === 0) {
          setStatus(`已录 ${count / 100} 秒 · PCM 峰值 ${peak}/32768 · 识别 ${detections} 次`);
          peak = 0;
        }
        return;
      }
      const message = JSON.parse(data);
      if (message.type === 'ready') setStatus('监听中，请说「Hi，乐鑫」');
      else if (message.type === 'wake') {
        detections++;
        addLog({ phrase: message.phrase, timestamp: message.timestamp, recordingSeconds: count / 100 });
        setStatus(`在录音 ${(count / 100).toFixed(2)} 秒识别到 ${message.phrase}，录音继续`);
      } else if (message.type === 'error') {
        error = message.message;
      }
    };
    ws.onclose = (event) => {
      finish(`测试录音 · ${(count / 100).toFixed(2)} 秒 · 识别 ${detections} 次${event.wasClean && !error ? '' : ' · 未完整结束'}`);
      setStatus(error || (event.wasClean ? `录音结束 · 识别 ${detections} 次` : '录音连接中断，已保留收到的音频'));
      socket.current = null;
      setStopping(false);
      setActive(false);
      onActive(false);
    };
  };

  return <div className="space-y-2">
    <button className="rounded bg-blue-700 px-2 py-1 text-white disabled:opacity-50"
      disabled={stopping || (disabled && !active)} onClick={() => {
        const ws = socket.current;
        if (!ws) start();
        else if (ws.readyState === WebSocket.OPEN) { ws.send('stop'); setStopping(true); }
        else ws.close();
      }}>{stopping ? '正在保存…' : active ? '停止测试' : '开始测试并录音'}</button>
    <p role="status">{status}</p>
    {clips.map(({ label, url }, index) => <div key={url} className="space-y-1 rounded bg-gray-800 p-2">
      <p>{label}</p>
      <audio className="w-full" controls preload="none" src={url} />
      <a className="text-blue-400" href={url} download={`rose-wake-${index + 1}.wav`}>下载 WAV</a>
    </div>)}
  </div>;
}
