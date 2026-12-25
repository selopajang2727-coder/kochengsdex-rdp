Blender 5.3 di desktop Kochengsdex
==================================

Saat login pertama, tugas Kochengsdex-Blender53 menyiapkan Blender 5.3.1 x64
portabel dan Mesa3D 26.3.2 MSVC x64. Untuk VM baru, siapkan unduhan sekitar
492 MB dan ruang kosong minimal 2 GiB. Instalasi tidak menahan startup RDP.
Folder program hanya berlaku untuk pengguna dan VM ini. Login berikutnya pada
VM yang sama memakai salinan yang telah diverifikasi. VM pengganti menyiapkan
ulang program dari template. Jangan menyimpan hasil penting di LocalAppData.

Buka %LOCALAPPDATA%\Kochengsdex\Blender melalui Explorer. Periksa prepare.log,
setup.json dan cpu.json. Folder tests berisi hasil setiap pengujian. Salin
.blend, tekstur dan hasil penting ke Documents sebelum mengakhiri sesi.

- Blender 5.3 - Software OpenGL membuka GUI dengan llvmpipe pada CPU. Periksa
  gui.json untuk nama renderer, versi OpenGL, PID dan hasil pengujian terakhir.
  Ini bukan indikator bahwa jendela masih aktif. Jika muncul peringatan driver,
  baca di desktop. Bila GUI tidak tersedia, gunakan CPU Test atau mode run.
- Blender 5.3 - CPU Test membuat proyek cube dengan 48 frame animasi, memuat
  ulang berkas .blend dan merender frame pertama menggunakan Cycles CPU.
- hardware.json di folder Blender Tools mencatat inventaris saat provisioning,
  bukan kemampuan OpenGL yang terukur di sesi interaktif.

PowerShell (jalankan di desktop Windows, bukan VPS):
  $tools = Join-Path $env:ProgramFiles 'Kochengsdex\Blender Tools'
  $cli = Join-Path $tools 'koch_blender.py'
  $py = (Get-ScheduledTask 'Kochengsdex-Blender53').Actions[0].Execute
  & $py -I $cli status
  & $py -I $cli test
  & $py -I $cli gui
  & $py -I $cli run --script "$HOME\Documents\scene.py" --args contoh

Mode run mengeksekusi Python tepercaya di dalam Blender tanpa GUI, maksimal
30 menit. Gunakan bpy.context.scene.render.engine = 'CYCLES' dan
bpy.context.scene.cycles.device = 'CPU' pada script Anda. Argumen tambahan
berada setelah '--' pada sys.argv. Skrip Python memiliki akses akun Anda.
Jangan menjalankan kode dari pihak yang tidak dipercaya.

MCP stdio opsional (klien yang berjalan pada mesin Windows yang sama):
  $venv = Join-Path $env:LOCALAPPDATA 'Kochengsdex\Blender\mcp-env'
  & $py -m venv $venv
  $mcpPython = Join-Path $venv 'Scripts\python.exe'
  & $mcpPython -m pip install 'mcp>=1.12,<2'
  & $mcpPython -I (Join-Path $tools 'blender_mcp.py')

Gunakan perintah terakhir sebagai proses stdio lokal pada klien MCP. Alat:
blender_status dan render_test_cube. Tidak ada listener jaringan, akses shell,
atau alat untuk menjalankan kode arbitrer melalui MCP. Klien OpenCode yang
berjalan di HP/VPS tidak otomatis terhubung dengan proses lokal di Windows.

Batas job workflow 360 menit termasuk provisioning. Waktu sesi tersisa
membatasi render. Mesa tidak menyediakan CUDA. Hindari scene berat di VM kecil.
