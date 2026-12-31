-- Marca "seguimiento de datos de facturación" de un proyecto. La activa y desactiva un usuario en el visor de
-- Seguimiento de Proyectos y la consultan los robots externos por la API (campo seguimiento_datos_facturacion).
-- Hay fila = marcado; no hay fila = desmarcado (así parten todos los proyectos). La fila se elimina cuando el
-- proyecto tiene datos de facturación. El sistema web solo guarda la marca: no hace seguimiento ni envía correos.
IF OBJECT_ID('dbo.ProyectoMarcaFacturacion', 'U') IS NULL
CREATE TABLE dbo.ProyectoMarcaFacturacion (
    IdProyecto numeric(10,0) NOT NULL CONSTRAINT PK_ProyectoMarcaFacturacion PRIMARY KEY,
    Usuario    nvarchar(150) NOT NULL,
    Fecha      datetime      NOT NULL
);
