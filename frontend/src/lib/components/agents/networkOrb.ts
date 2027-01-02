// This canvas is decorative. The controls, names, states and connections
// remain in the document even when a 2D context is unavailable.
const TAU = Math.PI * 2;
const { sin, cos } = Math;
const radius = 82;
const extent = 2 * radius;
const columns = 110;
const dust = Array.from({ length: 240 }, (_, i) => ({
	angle: i * 2.39996,
	distance: radius * (0.89 + (i % 31 / 31) ** 2 * 0.86),
	size: 0.25 + (i % 11) / 10,
}));

function paintOrb(ctx: CanvasRenderingContext2D, width: number, seconds: number): void {
	ctx.clearRect(0, 0, width, width);
	ctx.save();
	ctx.translate(width / 2, width / 2);
	ctx.scale(width / (2 * extent), width / (2 * extent));

	const light = ctx.createRadialGradient(0, 0, 0, 0, 0, radius * 1.92);
	light.addColorStop(0, '#0f3580');
	light.addColorStop(.30, '#124a9d');
	light.addColorStop(.47, '#146ad4');
	light.addColorStop(.51, '#3886f1d0');
	light.addColorStop(.58, '#166bff42');
	light.addColorStop(1, '#2074ff00');
	ctx.fillStyle = light;
	ctx.fillRect(-extent, -extent, 2 * extent, 2 * extent);

	ctx.fillStyle = '#87ccff';
	for (const particle of dust) {
		const angle = particle.angle + seconds * .032;
		ctx.globalAlpha = .48 + .29 * cos(seconds + angle * 4);
		ctx.beginPath();
		ctx.arc(cos(angle) * particle.distance, sin(angle) * particle.distance * .94, particle.size, 0, TAU);
		ctx.fill();
	}
	ctx.globalAlpha = 1;
	ctx.strokeStyle = '#64aaff35';
	ctx.beginPath();
	ctx.arc(0, 0, radius * 1.13, 0, TAU);
	ctx.stroke();
	ctx.strokeStyle = '#91c9ff70';
	ctx.beginPath();
	ctx.arc(0, 0, radius * 1.13, 3.8 + seconds * .06, 4.45 + seconds * .06);
	ctx.stroke();

	// Project rippling latitude lines into the plane. Brighter samples
	// mark the front of the sphere.
	ctx.globalCompositeOperation = 'lighter';
	ctx.rotate(-.34);
	ctx.lineWidth = .55;
	const rows = width < 220 ? 42 : 64;
	for (let i = 0; i < rows; i++) {
		const latitude = ((i + .5) / rows - .5) * Math.PI;
		const ring = cos(latitude);
		const height = sin(latitude);
		const drift = .06 * sin(5 * latitude + seconds * .5);
		ctx.fillStyle = i < rows / 2 ? '#6eeaff' : '#709bff';
		ctx.beginPath();
		for (let j = 0; j <= columns; j++) {
			const a = j * TAU / columns + .1 * seconds;
			const z = sin(a) * ring;
			const warp = sin(3 * a + 3 * latitude + seconds * .43) * .072
				+ cos(4 * a - 6 * latitude - seconds * .35) * .044;
			const tilt = .21 * sin(a * 2 + latitude * 3 + seconds * .45)
				+ .12 * cos(3 * a - 2 * latitude - seconds * .4);
			const x = (cos(a) * (1 + warp) + drift) * ring * radius;
			const y = (height * (1 + warp * .65) + ring * tilt) * radius;
			if (j) ctx.lineTo(x, y);
			else ctx.moveTo(x, y);
			if (j % 2 && z < 0) continue;
			const size = .94 + .29 * z;
			ctx.globalAlpha = .39 + .2 * z;
			ctx.fillRect(x, y, size, size);
		}
		ctx.strokeStyle = i < rows / 2 ? '#32aaff' : '#406aff';
		ctx.globalAlpha = .19;
		ctx.stroke();
	}
	ctx.restore();
}

export function networkOrb(canvas: HTMLCanvasElement): { destroy(): void } | void {
	if (typeof CanvasRenderingContext2D === 'undefined') return;
	const context = canvas.getContext('2d');
	if (!context) return;
	const ctx = context;
	const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
	let frame = 0;
	let last = 0;
	let visible = false;

	function animate(now: number): void {
		if (now - last >= 50) {
			last = now;
			paintOrb(ctx, canvas.width, now / 1000);
		}
		frame = requestAnimationFrame(animate);
	}

	function sync(): void {
		cancelAnimationFrame(frame);
		if (!visible || document.hidden) return;
		const pixels = Math.round(canvas.clientWidth * Math.min(window.devicePixelRatio || 1, 2));
		if (!pixels) return;
		if (canvas.width !== pixels) canvas.width = canvas.height = pixels;
		paintOrb(ctx, pixels, 0);
		if (!reduced.matches) frame = requestAnimationFrame(animate);
	}

	const observer = new IntersectionObserver(([entry]) => {
		visible = entry.isIntersecting;
		sync();
	});
	const resize = new ResizeObserver(sync);
	observer.observe(canvas);
	resize.observe(canvas);
	reduced.addEventListener('change', sync);
	document.addEventListener('visibilitychange', sync);

	return {
		destroy() {
			observer.disconnect();
			resize.disconnect();
			reduced.removeEventListener('change', sync);
			document.removeEventListener('visibilitychange', sync);
			cancelAnimationFrame(frame);
		},
	};
}
