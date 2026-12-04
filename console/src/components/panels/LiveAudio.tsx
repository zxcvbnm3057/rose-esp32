import { useEffect, useRef, useState } from 'react';

export function LiveAudio({ disabled, onActive }: { disabled: boolean; onActive: (active: boolean) => void }) {
  const cleanup = useRef<(() => void) | null>(null);
  const [active, setActive] = useState(false);
  const [status, setStatus] = useState('');
  useEffect(() => () => cleanup.current?.(), []);

  const start = async () => {
    if (cleanup.current) return;
    let context: AudioContext | undefined;
    let stream: MediaStream | undefined;
    let ws: WebSocket | undefined;
    let node: AudioWorkletNode | undefined;
    let stopped = false;
    const stop = () => {
      if (stopped) return;
      stopped = true;
      cleanup.current = null;
      ws?.close();
      node?.disconnect();
      stream?.getTracks().forEach((track) => track.stop());
      void context?.close();
      setActive(false);
      onActive(false);
    };
    cleanup.current = stop;
    setActive(true);
    onActive(true);
    setStatus('正在连接实时音频…');
    try {
      context = new AudioContext();
      await context.resume();
      if (stopped) return;
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, channelCount: 1 } });
      if (stopped) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      await context.audioWorklet.addModule('/console/live-audio.js');
      if (stopped) return;
      node = new AudioWorkletNode(context, 'rose-live-audio', { outputChannelCount: [1] });
      context.createMediaStreamSource(stream).connect(node);
      node.connect(context.destination);
      const url = new URL('/api/v1/audio/live', location.href);
      url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
      const socket = new WebSocket(url);
      ws = socket;
      socket.binaryType = 'arraybuffer';
      let ready = false;
      node.port.onmessage = ({ data }) => {
        if (!ready || socket.readyState !== WebSocket.OPEN) return;
        if (socket.bufferedAmount > 12800) {
          setStatus('实时音频发送拥堵，已结束通话');
          stop();
          return;
        }
        socket.send(data);
      };
      socket.onmessage = ({ data }) => {
        if (typeof data !== 'string') {
          node?.port.postMessage(data, [data]);
          return;
        }
        const message = JSON.parse(data);
        if (message.type === 'ready') {
          ready = true;
          setStatus('双向音频已连接');
        } else if (message.type === 'error') {
          setStatus(message.message);
          stop();
        }
      };
      socket.onclose = (event) => {
        if (stopped) return;
        setStatus(event.reason || '实时音频连接已关闭');
        stop();
      };
    } catch (error) {
      if (!stopped) {
        setStatus(error instanceof Error ? error.message : String(error));
        stop();
      }
    }
  };

  return (
    <section className="space-y-2 border-t border-gray-700 pt-3" aria-label="双向实时音频">
      <h3 className="font-semibold">双向实时音频</h3>
      <button disabled={disabled && !active} className="rounded bg-blue-700 px-2 py-1 text-white disabled:opacity-50"
        onClick={() => active ? (setStatus('通话已结束'), cleanup.current?.()) : void start()}>
        {active ? '结束通话' : '开始通话'}
      </button>
      <p role="status">{status}</p>
    </section>
  );
}
