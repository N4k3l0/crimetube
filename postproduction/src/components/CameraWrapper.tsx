import React from "react";
import { useCurrentFrame, useVideoConfig, interpolate, spring } from "remotion";

/**
 * CameraWrapper — applies scene-level camera movements to wrapped content.
 * Adapted from HyperEdit. Use selectively — shake for action, ken-burns for establishing.
 */

type CameraType = "zoom-in" | "zoom-out" | "pan-left" | "pan-right" | "pan-up" | "pan-down" | "ken-burns" | "shake" | "none";

interface Props {
  children: React.ReactNode;
  type: CameraType;
  intensity?: number; // 0.0-1.0, default 0.3
}

export const CameraWrapper: React.FC<Props> = ({ children, type, intensity = 0.3 }) => {
  const frame = useCurrentFrame();
  const { durationInFrames, fps } = useVideoConfig();

  const progress = interpolate(frame, [0, durationInFrames], [0, 1], { extrapolateRight: "clamp" });
  const smoothProgress = spring({
    frame,
    fps,
    config: { damping: 100, stiffness: 50 },
    durationInFrames,
  });

  let transform = "";
  const maxMove = intensity * 100;
  const maxZoom = 1 + intensity * 0.5;

  switch (type) {
    case "zoom-in":
      transform = `scale(${interpolate(smoothProgress, [0, 1], [1, maxZoom])})`;
      break;
    case "zoom-out":
      transform = `scale(${interpolate(smoothProgress, [0, 1], [maxZoom, 1])})`;
      break;
    case "pan-left":
      transform = `translateX(${interpolate(progress, [0, 1], [maxMove, -maxMove])}px)`;
      break;
    case "pan-right":
      transform = `translateX(${interpolate(progress, [0, 1], [-maxMove, maxMove])}px)`;
      break;
    case "pan-up":
      transform = `translateY(${interpolate(progress, [0, 1], [maxMove, -maxMove])}px)`;
      break;
    case "pan-down":
      transform = `translateY(${interpolate(progress, [0, 1], [-maxMove, maxMove])}px)`;
      break;
    case "ken-burns": {
      const kbScale = interpolate(smoothProgress, [0, 1], [1, maxZoom]);
      const kbX = interpolate(progress, [0, 1], [-maxMove * 0.3, maxMove * 0.3]);
      const kbY = interpolate(progress, [0, 1], [-maxMove * 0.2, maxMove * 0.2]);
      transform = `scale(${kbScale}) translate(${kbX}px, ${kbY}px)`;
      break;
    }
    case "shake": {
      const shakeIntensity = intensity * 8;
      const shakeX = Math.sin(frame * 0.5) * shakeIntensity + Math.sin(frame * 1.3) * shakeIntensity * 0.5;
      const shakeY = Math.cos(frame * 0.7) * shakeIntensity * 0.8 + Math.cos(frame * 1.1) * shakeIntensity * 0.3;
      const shakeRotate = Math.sin(frame * 0.3) * intensity * 0.5;
      transform = `translate(${shakeX}px, ${shakeY}px) rotate(${shakeRotate}deg)`;
      break;
    }
    default:
      transform = "none";
  }

  return (
    <div style={{ width: "100%", height: "100%", overflow: "hidden" }}>
      <div style={{ width: "100%", height: "100%", transform, transformOrigin: "center center" }}>
        {children}
      </div>
    </div>
  );
};
