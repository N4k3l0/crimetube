import React from "react";
import { useCurrentFrame, useVideoConfig, interpolate } from "remotion";

export const EndScreen: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  const opacity = interpolate(frame, [0, fps * 0.5], [0, 1], {
    extrapolateRight: "clamp",
  });

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        width: "100%",
        height: "100%",
        backgroundColor: "#000",
        opacity,
      }}
    >
      <p
        style={{
          color: "#666",
          fontSize: 24,
          fontFamily: "Inter, Arial, sans-serif",
          letterSpacing: "2px",
          textTransform: "uppercase",
        }}
      >
        A CRIMETUBE PRODUCTION
      </p>
    </div>
  );
};
