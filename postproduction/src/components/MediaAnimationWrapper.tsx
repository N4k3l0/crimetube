import React from "react";
import { useCurrentFrame, useVideoConfig, interpolate } from "remotion";

/**
 * MediaAnimationWrapper — applies Ken Burns/zoom/pan/parallax to video clips during playback.
 * Adapted from HyperEdit. Wraps <Video> elements to add subtle motion.
 */

type AnimationType = "ken-burns" | "zoom-in" | "zoom-out" | "pan-left" | "pan-right" | "pan-up" | "pan-down" | "rotate" | "parallax" | "none";

interface Props {
  children: React.ReactNode;
  animationType?: AnimationType;
  intensity?: number; // 0.0-1.0, default 0.3
}

export const MediaAnimationWrapper: React.FC<Props> = ({
  children,
  animationType = "none",
  intensity = 0.3,
}) => {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();

  const progress = interpolate(frame, [0, durationInFrames], [0, 1], { extrapolateRight: "clamp" });
  const maxMove = intensity * 50;
  const maxZoom = 1 + intensity * 0.4;

  let transform = "";

  switch (animationType) {
    case "ken-burns": {
      const scale = interpolate(progress, [0, 1], [1, maxZoom]);
      const x = interpolate(progress, [0, 1], [-maxMove * 0.5, maxMove * 0.5]);
      const y = interpolate(progress, [0, 1], [-maxMove * 0.3, maxMove * 0.3]);
      transform = `scale(${scale}) translate(${x}px, ${y}px)`;
      break;
    }
    case "zoom-in":
      transform = `scale(${interpolate(progress, [0, 1], [1, maxZoom])})`;
      break;
    case "zoom-out":
      transform = `scale(${interpolate(progress, [0, 1], [maxZoom, 1])})`;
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
    case "rotate": {
      const rotation = interpolate(progress, [0, 1], [0, intensity * 10]);
      transform = `rotate(${rotation}deg)`;
      break;
    }
    case "parallax": {
      const parallaxX = Math.sin(frame * 0.02) * maxMove * 0.3;
      const parallaxY = Math.cos(frame * 0.015) * maxMove * 0.2;
      transform = `translate(${parallaxX}px, ${parallaxY}px)`;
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
