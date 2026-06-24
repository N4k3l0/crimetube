import React from "react";
import { useCurrentFrame, useVideoConfig, spring, interpolate } from "remotion";

interface Props {
  value: number;
  prefix?: string;
  suffix?: string;
  label?: string;
  color?: string;
  fontSize?: number;
  style?: "card" | "gradient" | "neon" | "minimal" | "simple";
}

export const Counter: React.FC<Props> = ({
  value,
  prefix = "",
  suffix = "",
  label = "",
  color = "#ffffff",
  fontSize = 80,
  style = "gradient",
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();

  const progress = spring({
    frame,
    fps,
    config: { damping: 50, stiffness: 100, mass: 0.5 },
  });

  const displayValue = Math.floor(value * progress);
  const formatted = displayValue.toLocaleString();

  const entryScale = spring({
    frame,
    fps,
    config: { damping: 12, stiffness: 200 },
  });

  const opacity = interpolate(frame, [0, 15], [0, 1], {
    extrapolateRight: "clamp",
  });

  const exitOpacity = interpolate(
    frame,
    [durationInFrames - fps * 0.5, durationInFrames],
    [1, 0],
    { extrapolateLeft: "clamp", extrapolateRight: "clamp" }
  );

  const getStyle = (): React.CSSProperties => {
    switch (style) {
      case "neon":
        return {
          textShadow: `0 0 10px ${color}, 0 0 20px ${color}, 0 0 40px ${color}, 0 0 80px ${color}`,
        };
      case "gradient":
        return {
          background: "linear-gradient(135deg, #fff 0%, #aaa 100%)",
          WebkitBackgroundClip: "text",
          WebkitTextFillColor: "transparent",
        };
      case "card":
        return {
          backgroundColor: "rgba(0,0,0,0.7)",
          padding: "20px 40px",
          borderRadius: 16,
          border: "1px solid rgba(255,255,255,0.2)",
        };
      default:
        return {};
    }
  };

  return (
    <div
      style={{
        position: "absolute",
        top: 0,
        left: 0,
        width: "100%",
        height: "100%",
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        opacity: opacity * exitOpacity,
        transform: `scale(${entryScale})`,
      }}
    >
      <div
        style={{
          color,
          fontSize,
          fontFamily: "Inter, Arial Black, sans-serif",
          fontWeight: 900,
          textShadow: "2px 2px 8px rgba(0,0,0,0.5)",
          ...getStyle(),
        }}
      >
        {prefix}
        {formatted}
        {suffix}
      </div>
      {label && (
        <div
          style={{
            color: "#aaa",
            fontSize: fontSize * 0.3,
            fontFamily: "Inter, Arial, sans-serif",
            fontWeight: 600,
            letterSpacing: "2px",
            textTransform: "uppercase",
            marginTop: 8,
          }}
        >
          {label}
        </div>
      )}
    </div>
  );
};
